<#
.SYNOPSIS
    One-click Windows PowerShell 5.1 orchestration helper for the tri-project stack:
    llmGateWay (port 9000) + OrderAgent (port 8000) + agentStress.

.DESCRIPTION
    Supports both Docker Compose deployment (-Mode docker) and zero-Docker local
    plain-HTTP direct-connect development (-Mode local), in either zero-cost mock
    mode (-Profile mock) or real upstream cloud mode (-Profile live).

    Compatible with Windows PowerShell 5.1+ (no PS7-only syntax).
    Never prints API keys or secret values to the console.

.EXAMPLE
    .\deploy\trilogy\trilogy.ps1 -Action init-env
.EXAMPLE
    .\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action up
.EXAMPLE
    .\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action up
.EXAMPLE
    .\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action smoke -WithStress
.EXAMPLE
    .\deploy\trilogy\trilogy.ps1 -Mode local -Action down
#>

[CmdletBinding()]
param(
    [ValidateSet('docker', 'local')]
    [string]$Mode = 'docker',

    [ValidateSet('mock', 'live')]
    [string]$Profile = 'mock',

    [ValidateSet('up', 'down', 'status', 'logs', 'smoke', 'init-env')]
    [string]$Action = 'up',

    [ValidateRange(1, 65535)]
    [int]$GatewayPort = 9000,

    [ValidateRange(1, 65535)]
    [int]$OrderAgentPort = 8000,

    [ValidateRange(1, 2000)]
    [int]$Tail = 60,

    [ValidateSet('all', 'llmgateway', 'orderagent')]
    [string]$Service = 'all',

    [switch]$Follow,
    [switch]$Force,
    [switch]$NoSync,
    [switch]$WithStress,
    [string]$StressPreset = ''
)

$ErrorActionPreference = 'Stop'

# ---------------------------------------------------------------------------
# Paths & Constants
# ---------------------------------------------------------------------------
$TrilogyDir = $PSScriptRoot
$GatewayRepoRoot = (Resolve-Path (Join-Path $TrilogyDir '..\..')).Path
$ComposeFile = Join-Path $TrilogyDir 'compose.trilogy.yaml'
$EnvExampleFile = Join-Path $TrilogyDir '.env.trilogy.example'
$EnvFile = Join-Path $TrilogyDir '.env.trilogy'

$RuntimeDir = Join-Path $GatewayRepoRoot 'runtime\trilogy'
$LogDir = Join-Path $RuntimeDir 'logs'
$ReportsDir = Join-Path $RuntimeDir 'reports'
$PidFile = Join-Path $RuntimeDir 'pids.json'

$MockGatewayConfig = 'configs/gateway_tri_project_demo.yaml'
$LiveGatewayConfig = 'configs/gateway_orderagent_deepseek.yaml'

$SensitiveKeys = @(
    'DEEP_API_KEY',
    'QIWEN_API_KEY',
    'ORDERAGENT_GATEWAY_KEY',
    'LLM_GATEWAY_API_KEY',
    'LLMGATEWAY_ADMIN_KEY',
    'RAGFLOW_API_KEY',
    'LANGFUSE_SECRET_KEY',
    'LANGFUSE_PUBLIC_KEY'
)

# ---------------------------------------------------------------------------
# Logging Helpers (never print secret values)
# ---------------------------------------------------------------------------
function Write-Info {
    param([string]$Message)
    Write-Host "[trilogy] $Message" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Message)
    Write-Host "[OK]      $Message" -ForegroundColor Green
}

function Write-WarnMsg {
    param([string]$Message)
    Write-Host "[WARN]    $Message" -ForegroundColor Yellow
}

function Write-ErrMsg {
    param([string]$Message)
    Write-Host "[ERROR]   $Message" -ForegroundColor Red
}

function Ensure-Directory {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
    }
}

# ---------------------------------------------------------------------------
# .env Parsing & Writing Helpers (UTF-8 without BOM; PS 5.1 safe)
# ---------------------------------------------------------------------------
function Read-DotEnvFile {
    param([string]$Path)
    $result = @{}
    if (-not (Test-Path -LiteralPath $Path)) {
        return $result
    }
    $rawLines = [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)
    foreach ($rawLine in $rawLines) {
        $line = $rawLine
        if ($line.Length -gt 0 -and [int]$line[0] -eq 0xFEFF) {
            $line = $line.Substring(1)
        }
        $trimmed = $line.Trim()
        if ($trimmed.Length -eq 0 -or $trimmed.StartsWith('#')) {
            continue
        }
        if ($trimmed.StartsWith('export ')) {
            $trimmed = $trimmed.Substring(7).Trim()
        }
        $eqIdx = $trimmed.IndexOf('=')
        if ($eqIdx -le 0) {
            continue
        }
        $key = $trimmed.Substring(0, $eqIdx).Trim()
        $val = $trimmed.Substring($eqIdx + 1).Trim()
        if ($val.Length -ge 2) {
            if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
                $val = $val.Substring(1, $val.Length - 2)
            }
        }
        if ($key.Length -gt 0) {
            $result[$key] = $val
        }
    }
    return $result
}

function Get-EffectiveSetting {
    param(
        [hashtable]$EnvMap,
        [string]$Key,
        [string]$DefaultValue = ''
    )
    $procVal = [System.Environment]::GetEnvironmentVariable($Key, 'Process')
    if (-not [string]::IsNullOrEmpty($procVal)) {
        return $procVal
    }
    if ($EnvMap.ContainsKey($Key) -and -not [string]::IsNullOrEmpty($EnvMap[$Key])) {
        return $EnvMap[$Key]
    }
    return $DefaultValue
}

function Resolve-SiblingPath {
    param(
        [string]$RawPath,
        [string]$BaseDir
    )
    if ([string]::IsNullOrWhiteSpace($RawPath)) {
        return ''
    }
    $normalized = $RawPath.Replace('/', '\')
    if ([System.IO.Path]::IsPathRooted($normalized)) {
        return [System.IO.Path]::GetFullPath($normalized)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $BaseDir $normalized))
}

function Get-ResolvedRepoPaths {
    param([hashtable]$EnvMap)
    $rawOrderAgent = Get-EffectiveSetting -EnvMap $EnvMap -Key 'ORDERAGENT_DIR' -DefaultValue '../../../orderagent'
    $rawAgentStress = Get-EffectiveSetting -EnvMap $EnvMap -Key 'AGENTSTRESS_DIR' -DefaultValue '../../../fightProfile/agentStress'
    return @{
        GatewayDir     = $GatewayRepoRoot
        OrderAgentDir  = Resolve-SiblingPath -RawPath $rawOrderAgent -BaseDir $TrilogyDir
        AgentStressDir = Resolve-SiblingPath -RawPath $rawAgentStress -BaseDir $TrilogyDir
    }
}

function Get-GatewayConfigForProfile {
    param(
        [hashtable]$EnvMap,
        [string]$SelectedProfile
    )
    if ($SelectedProfile -eq 'live') {
        return $LiveGatewayConfig
    }
    return $MockGatewayConfig
}

function Format-DotEnvValue {
    param([string]$Value)
    if ($null -eq $Value) {
        return ''
    }
    if ($Value -match '[\s#"'']') {
        $escaped = $Value.Replace('\', '\\').Replace('"', '\"')
        return '"' + $escaped + '"'
    }
    return $Value
}

# ---------------------------------------------------------------------------
# Process & Network Helpers (Windows PowerShell 5.1 safe)
# ---------------------------------------------------------------------------
function Invoke-NativeQuiet {
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $FilePath @Arguments 2>&1
        $code = [int]$LASTEXITCODE
        return @{
            ExitCode = $code
            Output   = ($output | Out-String).Trim()
        }
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

function Invoke-NativeStream {
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $FilePath @Arguments | Out-Host
        return [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

function Test-TcpPortOpen {
    param(
        [string]$HostName = '127.0.0.1',
        [int]$Port,
        [int]$TimeoutMs = 500
    )
    $client = $null
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $async = $client.BeginConnect($HostName, $Port, $null, $null)
        $connected = $async.AsyncWaitHandle.WaitOne($TimeoutMs, $false)
        if ($connected -and $client.Connected) {
            $client.EndConnect($async)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        if ($null -ne $client) {
            try { $client.Close() } catch {}
        }
    }
}

function Test-HttpHealth {
    param(
        [string]$Url,
        [int]$TimeoutSec = 3
    )
    try {
        $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec -ErrorAction Stop
        $body = $null
        try {
            $body = $resp.Content | ConvertFrom-Json
        } catch {}
        return @{
            Ok         = ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 300)
            StatusCode = [int]$resp.StatusCode
            Body       = $body
            Error      = ''
        }
    } catch {
        return @{
            Ok         = $false
            StatusCode = 0
            Body       = $null
            Error      = $_.Exception.Message
        }
    }
}

function Wait-HttpHealthy {
    param(
        [string]$Name,
        [string]$Url,
        [int]$TimeoutSeconds = 45,
        [int]$WatchPid = 0
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ($WatchPid -gt 0) {
            $proc = Get-Process -Id $WatchPid -ErrorAction SilentlyContinue
            if ($null -eq $proc) {
                return @{
                    Ok    = $false
                    Error = "$Name process (PID $WatchPid) exited before becoming healthy."
                }
            }
        }
        $probe = Test-HttpHealth -Url $Url -TimeoutSec 2
        if ($probe.Ok) {
            return @{
                Ok         = $true
                StatusCode = $probe.StatusCode
                Body       = $probe.Body
                Error      = ''
            }
        }
        Start-Sleep -Milliseconds 600
    }
    return @{
        Ok    = $false
        Error = "Timed out after ${TimeoutSeconds}s waiting for $Name health at $Url"
    }
}

function Test-ProcessAlive {
    param([int]$ProcessId)
    if ($ProcessId -le 0) {
        return $false
    }
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    return ($null -ne $p)
}

function Stop-ProcessTree {
    param([int]$RootPid)
    if ($RootPid -le 0) {
        return
    }
    if (-not (Test-ProcessAlive -ProcessId $RootPid)) {
        return
    }
    try {
        $allProcs = Get-CimInstance -ClassName Win32_Process -ErrorAction SilentlyContinue
        $childrenByParent = @{}
        foreach ($p in $allProcs) {
            $ppid = [int]$p.ParentProcessId
            if (-not $childrenByParent.ContainsKey($ppid)) {
                $childrenByParent[$ppid] = New-Object System.Collections.ArrayList
            }
            [void]$childrenByParent[$ppid].Add([int]$p.ProcessId)
        }
        $ordered = New-Object System.Collections.ArrayList
        $stack = New-Object System.Collections.Stack
        $stack.Push($RootPid)
        while ($stack.Count -gt 0) {
            $curr = [int]$stack.Pop()
            [void]$ordered.Add($curr)
            if ($childrenByParent.ContainsKey($curr)) {
                foreach ($childPid in $childrenByParent[$curr]) {
                    $stack.Push($childPid)
                }
            }
        }
        for ($i = $ordered.Count - 1; $i -ge 0; $i--) {
            $targetPid = [int]$ordered[$i]
            Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
        }
    } catch {
        # Fallback to taskkill /T /F if WMI/CIM is unavailable
        $null = Invoke-NativeQuiet -FilePath 'taskkill.exe' -Arguments @('/PID', "$RootPid", '/T', '/F')
    }
    if (Test-ProcessAlive -ProcessId $RootPid) {
        $null = Invoke-NativeQuiet -FilePath 'taskkill.exe' -Arguments @('/PID', "$RootPid", '/T', '/F')
    }
}

function Start-DetachedWithEnv {
    param(
        [string]$FilePath,
        [string[]]$ArgumentList,
        [string]$WorkingDirectory,
        [string]$StdoutLog,
        [string]$StderrLog,
        [hashtable]$EnvOverrides
    )
    $saved = @{}
    foreach ($k in $EnvOverrides.Keys) {
        $saved[$k] = [System.Environment]::GetEnvironmentVariable($k, 'Process')
        $newVal = $EnvOverrides[$k]
        if ($null -eq $newVal) {
            [System.Environment]::SetEnvironmentVariable($k, $null, 'Process')
        } else {
            [System.Environment]::SetEnvironmentVariable($k, [string]$newVal, 'Process')
        }
    }
    try {
        $proc = Start-Process -FilePath $FilePath `
            -ArgumentList $ArgumentList `
            -WorkingDirectory $WorkingDirectory `
            -RedirectStandardOutput $StdoutLog `
            -RedirectStandardError $StderrLog `
            -WindowStyle Hidden `
            -PassThru
        return $proc
    } finally {
        foreach ($k in $saved.Keys) {
            [System.Environment]::SetEnvironmentVariable($k, $saved[$k], 'Process')
        }
    }
}

function Show-LogTailSafe {
    param(
        [string]$Path,
        [int]$Lines = 20
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    Write-Host "--- Tail of $Path ---" -ForegroundColor DarkGray
    Get-Content -LiteralPath $Path -Tail $Lines -ErrorAction SilentlyContinue | ForEach-Object {
        Write-Host $_
    }
}

function Show-EndpointsBanner {
    param(
        [string]$ActiveMode,
        [string]$ActiveProfile,
        [int]$GwPort,
        [int]$OaPort
    )
    Write-Host ''
    Write-Host '====================================================================' -ForegroundColor Green
    Write-Host " Tri-Project Stack Ready  (Mode: $ActiveMode | Profile: $ActiveProfile)" -ForegroundColor Green
    Write-Host '====================================================================' -ForegroundColor Green
    Write-Host ("  llmGateWay Dashboard : http://127.0.0.1:{0}/dashboard" -f $GwPort)
    Write-Host ("  llmGateWay Health    : http://127.0.0.1:{0}/api/health" -f $GwPort)
    Write-Host ("  llmGateWay Metrics   : http://127.0.0.1:{0}/metrics" -f $GwPort)
    Write-Host ("  llmGateWay OpenAI v1 : http://127.0.0.1:{0}/v1/chat/completions" -f $GwPort)
    Write-Host ("  OrderAgent Mall UI   : http://127.0.0.1:{0}/" -f $OaPort)
    Write-Host ("  OrderAgent Health    : http://127.0.0.1:{0}/api/health" -f $OaPort)
    Write-Host ("  OrderAgent Catalog   : http://127.0.0.1:{0}/api/catalog" -f $OaPort)
    if ($ActiveMode -eq 'local') {
        Write-Host ("  Local Logs Directory : {0}" -f $LogDir)
    }
    Write-Host '====================================================================' -ForegroundColor Green
    Write-Host ''
}

# ---------------------------------------------------------------------------
# Action: init-env
# ---------------------------------------------------------------------------
function Invoke-InitEnv {
    if (-not (Test-Path -LiteralPath $EnvExampleFile)) {
        Write-ErrMsg "Template file not found: $EnvExampleFile"
        exit 1
    }
    if ((Test-Path -LiteralPath $EnvFile) -and (-not $Force)) {
        Write-WarnMsg "File already exists: $EnvFile"
        Write-Info 'Pass -Force to regenerate it from .env.trilogy.example.'
        return
    }

    $templateLines = [System.IO.File]::ReadAllLines($EnvExampleFile, [System.Text.Encoding]::UTF8)
    $exampleMap = Read-DotEnvFile -Path $EnvExampleFile
    $paths = Get-ResolvedRepoPaths -EnvMap $exampleMap
    $orderAgentEnvPath = Join-Path $paths.OrderAgentDir '.env'

    $syncValues = @{}
    $syncedKeyNames = New-Object System.Collections.ArrayList

    if ((-not $NoSync) -and (Test-Path -LiteralPath $orderAgentEnvPath)) {
        Write-Info "Found OrderAgent .env at $orderAgentEnvPath; syncing allowed keys (secret values are NEVER printed)."
        $sourceMap = Read-DotEnvFile -Path $orderAgentEnvPath
        $allowedDirectKeys = @(
            'DEEP_API_KEY',
            'DEEP_MODEL',
            'QIWEN_API_KEY',
            'QIWEN_BASE_URL',
            'QIANWEN',
            'RAGFLOW_API_URL',
            'RAGFLOW_API_KEY',
            'RAGFLOW_DATASET_NAME',
            'RAGFLOW_ASSISTANT_NAME',
            'RAGFLOW_QUALITY_THINKING',
            'RAGFLOW_EXPERIENCE_RERANK',
            'LANGFUSE_ENABLED',
            'LANGFUSE_SECRET_KEY',
            'LANGFUSE_PUBLIC_KEY',
            'LANGFUSE_BASE_URL',
            'LANGFUSE_CONTENT_ENABLED'
        )
        foreach ($key in $allowedDirectKeys) {
            if ($sourceMap.ContainsKey($key) -and -not [string]::IsNullOrWhiteSpace($sourceMap[$key])) {
                $syncValues[$key] = $sourceMap[$key]
                [void]$syncedKeyNames.Add($key)
            }
        }
        # Support legacy DEEP-SEEK key from OrderAgent .env if DEEP_MODEL was not explicitly set
        if ((-not $syncValues.ContainsKey('DEEP_MODEL')) -and $sourceMap.ContainsKey('DEEP-SEEK') -and -not [string]::IsNullOrWhiteSpace($sourceMap['DEEP-SEEK'])) {
            $syncValues['DEEP_MODEL'] = $sourceMap['DEEP-SEEK']
            [void]$syncedKeyNames.Add('DEEP_MODEL (from DEEP-SEEK)')
        }
    } elseif ($NoSync) {
        Write-Info 'Skipping sync from OrderAgent .env (-NoSync specified).'
    } else {
        Write-Info "No OrderAgent .env found at $orderAgentEnvPath; creating clean template copy."
    }

    $outLines = New-Object System.Collections.ArrayList
    foreach ($line in $templateLines) {
        $trimmed = $line.Trim()
        if ($trimmed.Length -gt 0 -and (-not $trimmed.StartsWith('#')) -and $trimmed.Contains('=')) {
            $eqIdx = $trimmed.IndexOf('=')
            $key = $trimmed.Substring(0, $eqIdx).Trim()
            if ($syncValues.ContainsKey($key)) {
                $formatted = Format-DotEnvValue -Value $syncValues[$key]
                [void]$outLines.Add("${key}=${formatted}")
                continue
            }
        }
        [void]$outLines.Add($line)
    }

    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $content = ($outLines.ToArray() -join "`n") + "`n"
    [System.IO.File]::WriteAllText($EnvFile, $content, $utf8NoBom)

    Write-Ok "Created gitignored env file: $EnvFile"
    if ($syncedKeyNames.Count -gt 0) {
        foreach ($name in $syncedKeyNames) {
            $isSecret = $false
            foreach ($sk in $SensitiveKeys) {
                if ($name -eq $sk) {
                    $isSecret = $true
                    break
                }
            }
            if ($isSecret) {
                Write-Host "  [SYNCED] $name (redacted)" -ForegroundColor DarkGreen
            } else {
                Write-Host "  [SYNCED] $name" -ForegroundColor DarkGreen
            }
        }
    }
    Write-Info 'Next steps:'
    Write-Info '  Mock mode (zero-cost): .\deploy\trilogy\trilogy.ps1 -Mode docker -Profile mock -Action up'
    Write-Info '  Live mode (cloud API): .\deploy\trilogy\trilogy.ps1 -Mode docker -Profile live -Action up'
    Write-Info '  Local direct HTTP    : .\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action up'
}

# ---------------------------------------------------------------------------
# Docker Mode Helpers & Actions
# ---------------------------------------------------------------------------
function Assert-DockerDaemonReady {
    $dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
    if ($null -eq $dockerCmd) {
        Write-ErrMsg 'Docker CLI was not found in PATH.'
        Write-Host '  1. Install Docker Desktop for Windows: https://www.docker.com/products/docker-desktop/' -ForegroundColor Yellow
        Write-Host '  2. Or run local plain-HTTP mode without Docker right now:' -ForegroundColor Yellow
        Write-Host '     .\deploy\trilogy\trilogy.ps1 -Mode local -Profile mock -Action up' -ForegroundColor White
        exit 1
    }

    $probe = Invoke-NativeQuiet -FilePath 'docker' -Arguments @('info', '--format', '{{.ServerVersion}}')
    if ($probe.ExitCode -ne 0) {
        Write-ErrMsg 'Docker Desktop daemon is NOT running (docker info failed).'
        Write-Host ''
        Write-Host 'How to fix:' -ForegroundColor Yellow
        Write-Host '  Option A (Docker mode): Launch Docker Desktop on Windows and wait until the Linux engine shows "Running", then re-run this command.' -ForegroundColor White
        Write-Host '  Option B (Zero-Docker local plain-HTTP mode): Run immediately without Docker:' -ForegroundColor White
        Write-Host ("     .\deploy\trilogy\trilogy.ps1 -Mode local -Profile {0} -Action up" -f $Profile) -ForegroundColor Cyan
        Write-Host ''
        exit 1
    }
    Write-Info ("Docker Engine ready (server v{0})." -f $probe.Output)
}

function Build-DockerComposeBaseArgs {
    $argsList = New-Object System.Collections.ArrayList
    [void]$argsList.Add('compose')
    [void]$argsList.Add('-f')
    [void]$argsList.Add($ComposeFile)
    if (Test-Path -LiteralPath $EnvFile) {
        [void]$argsList.Add('--env-file')
        [void]$argsList.Add($EnvFile)
    } elseif (Test-Path -LiteralPath $EnvExampleFile) {
        [void]$argsList.Add('--env-file')
        [void]$argsList.Add($EnvExampleFile)
    }
    return ,([string[]]$argsList.ToArray([string]))
}

function Invoke-DockerComposeWithProfileEnv {
    param(
        [hashtable]$EnvMap,
        [string[]]$ComposeSubArgs
    )
    $gwConfig = Get-GatewayConfigForProfile -EnvMap $EnvMap -SelectedProfile $Profile
    $overrides = @{
        'LLMGATEWAY_CONFIG' = $gwConfig
        'LLMGATEWAY_PORT'   = "$GatewayPort"
        'ORDERAGENT_PORT'   = "$OrderAgentPort"
    }

    $saved = @{}
    foreach ($k in $overrides.Keys) {
        $saved[$k] = [System.Environment]::GetEnvironmentVariable($k, 'Process')
        [System.Environment]::SetEnvironmentVariable($k, $overrides[$k], 'Process')
    }
    try {
        $baseArgs = Build-DockerComposeBaseArgs
        $allArgs = New-Object System.Collections.ArrayList
        foreach ($a in $baseArgs) { [void]$allArgs.Add($a) }
        foreach ($a in $ComposeSubArgs) { [void]$allArgs.Add($a) }
        return Invoke-NativeStream -FilePath 'docker' -Arguments ([string[]]$allArgs.ToArray([string]))
    } finally {
        foreach ($k in $saved.Keys) {
            [System.Environment]::SetEnvironmentVariable($k, $saved[$k], 'Process')
        }
    }
}

function Invoke-DockerAction {
    $envMap = Read-DotEnvFile -Path $EnvFile
    $paths = Get-ResolvedRepoPaths -EnvMap $envMap

    switch ($Action) {
        'up' {
            Assert-DockerDaemonReady
            Ensure-Directory -Path $ReportsDir
            if ($Profile -eq 'live') {
                $hasDeep = -not [string]::IsNullOrWhiteSpace((Get-EffectiveSetting -EnvMap $envMap -Key 'DEEP_API_KEY'))
                $hasQwen = -not [string]::IsNullOrWhiteSpace((Get-EffectiveSetting -EnvMap $envMap -Key 'QIWEN_API_KEY'))
                if ((-not $hasDeep) -and (-not $hasQwen)) {
                    Write-WarnMsg 'Live profile selected, but neither DEEP_API_KEY nor QIWEN_API_KEY is set.'
                    Write-WarnMsg 'Run `.\deploy\trilogy\trilogy.ps1 -Action init-env` or populate deploy/trilogy/.env.trilogy first.'
                }
            }
            if (-not (Test-Path -LiteralPath $paths.OrderAgentDir)) {
                Write-ErrMsg "OrderAgent repository directory not found: $($paths.OrderAgentDir)"
                Write-Info 'Set ORDERAGENT_DIR in deploy/trilogy/.env.trilogy or your environment.'
                exit 1
            }

            Write-Info ("Starting Docker tri-project stack (Profile: {0}, Gateway: :{1}, OrderAgent: :{2})..." -f $Profile, $GatewayPort, $OrderAgentPort)
            $code = Invoke-DockerComposeWithProfileEnv -EnvMap $envMap -ComposeSubArgs @('up', '--build', '-d')
            if ($code -ne 0) {
                Write-ErrMsg "docker compose up failed with exit code $code."
                exit $code
            }

            Write-Info 'Waiting for llmGateWay health...'
            $gwCheck = Wait-HttpHealthy -Name 'llmGateWay' -Url ("http://127.0.0.1:{0}/api/health" -f $GatewayPort) -TimeoutSeconds 60
            if (-not $gwCheck.Ok) {
                Write-ErrMsg $gwCheck.Error
                exit 1
            }
            Write-Ok ("llmGateWay healthy on 127.0.0.1:{0}" -f $GatewayPort)

            Write-Info 'Waiting for OrderAgent health...'
            $oaCheck = Wait-HttpHealthy -Name 'OrderAgent' -Url ("http://127.0.0.1:{0}/api/health" -f $OrderAgentPort) -TimeoutSeconds 60
            if (-not $oaCheck.Ok) {
                Write-ErrMsg $oaCheck.Error
                exit 1
            }
            Write-Ok ("OrderAgent healthy on 127.0.0.1:{0}" -f $OrderAgentPort)

            Show-EndpointsBanner -ActiveMode 'docker' -ActiveProfile $Profile -GwPort $GatewayPort -OaPort $OrderAgentPort
        }
        'down' {
            Assert-DockerDaemonReady
            Write-Info 'Stopping Docker tri-project stack...'
            $code = Invoke-DockerComposeWithProfileEnv -EnvMap $envMap -ComposeSubArgs @('--profile', 'stress', 'down')
            if ($code -ne 0) {
                Write-ErrMsg "docker compose down failed with exit code $code."
                exit $code
            }
            Write-Ok 'Docker tri-project stack stopped.'
        }
        'status' {
            Assert-DockerDaemonReady
            $null = Invoke-DockerComposeWithProfileEnv -EnvMap $envMap -ComposeSubArgs @('ps')
            Show-HttpStatusSummary -GwPort $GatewayPort -OaPort $OrderAgentPort
        }
        'logs' {
            Assert-DockerDaemonReady
            $subArgs = New-Object System.Collections.ArrayList
            [void]$subArgs.Add('logs')
            [void]$subArgs.Add('--tail')
            [void]$subArgs.Add("$Tail")
            if ($Follow) {
                [void]$subArgs.Add('-f')
            }
            if ($Service -ne 'all') {
                [void]$subArgs.Add($Service)
            }
            $code = Invoke-DockerComposeWithProfileEnv -EnvMap $envMap -ComposeSubArgs ([string[]]$subArgs.ToArray([string]))
            if ($code -ne 0) {
                exit $code
            }
        }
    }
}

# ---------------------------------------------------------------------------
# Local Direct-Connect Plain-HTTP Mode Actions
# ---------------------------------------------------------------------------
function Read-LocalPidState {
    if (-not (Test-Path -LiteralPath $PidFile)) {
        return $null
    }
    try {
        return (Get-Content -LiteralPath $PidFile -Raw -Encoding UTF8 | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Invoke-LocalUp {
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($null -eq $uvCmd) {
        Write-ErrMsg 'uv was not found in PATH. Install uv (https://docs.astral.sh/uv/) before using -Mode local.'
        exit 1
    }
    $uvExe = $uvCmd.Source

    $envMap = Read-DotEnvFile -Path $EnvFile
    $paths = Get-ResolvedRepoPaths -EnvMap $envMap
    if (-not (Test-Path -LiteralPath $paths.OrderAgentDir)) {
        Write-ErrMsg "OrderAgent repository directory not found: $($paths.OrderAgentDir)"
        Write-Info 'Set ORDERAGENT_DIR in deploy/trilogy/.env.trilogy or your environment.'
        exit 1
    }

    $existing = Read-LocalPidState
    if ($null -ne $existing) {
        $gwAlive = Test-ProcessAlive -ProcessId ([int]$existing.gateway_pid)
        $oaAlive = Test-ProcessAlive -ProcessId ([int]$existing.orderagent_pid)
        if ($gwAlive -or $oaAlive) {
            Write-ErrMsg 'A local trilogy stack is already running according to runtime/trilogy/pids.json.'
            Write-Info 'Run `.\deploy\trilogy\trilogy.ps1 -Mode local -Action down` first.'
            exit 1
        }
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    }

    if (Test-TcpPortOpen -Port $GatewayPort) {
        Write-ErrMsg "Port $GatewayPort is already in use. Stop the existing service or pass -GatewayPort <port>."
        exit 1
    }
    if (Test-TcpPortOpen -Port $OrderAgentPort) {
        Write-ErrMsg "Port $OrderAgentPort is already in use. Stop the existing service or pass -OrderAgentPort <port>."
        exit 1
    }

    Ensure-Directory -Path $RuntimeDir
    Ensure-Directory -Path $LogDir
    Ensure-Directory -Path $ReportsDir

    $gwConfig = Get-GatewayConfigForProfile -EnvMap $envMap -SelectedProfile $Profile
    $gwKey = Get-EffectiveSetting -EnvMap $envMap -Key 'ORDERAGENT_GATEWAY_KEY' -DefaultValue 'gw-orderagent-demo'
    $stressKey = Get-EffectiveSetting -EnvMap $envMap -Key 'LLM_GATEWAY_API_KEY' -DefaultValue 'gw-agentstress-demo'
    $adminKey = Get-EffectiveSetting -EnvMap $envMap -Key 'LLMGATEWAY_ADMIN_KEY' -DefaultValue ''
    $deepKey = Get-EffectiveSetting -EnvMap $envMap -Key 'DEEP_API_KEY' -DefaultValue ''
    $qwenKey = Get-EffectiveSetting -EnvMap $envMap -Key 'QIWEN_API_KEY' -DefaultValue ''
    $deepModel = Get-EffectiveSetting -EnvMap $envMap -Key 'DEEP_MODEL' -DefaultValue 'deepseek-v4-flash'

    if ($Profile -eq 'live' -and [string]::IsNullOrWhiteSpace($deepKey) -and [string]::IsNullOrWhiteSpace($qwenKey)) {
        Write-WarnMsg 'Live profile selected, but neither DEEP_API_KEY nor QIWEN_API_KEY is configured.'
        Write-WarnMsg 'Run `.\deploy\trilogy\trilogy.ps1 -Action init-env` or set them in deploy/trilogy/.env.trilogy.'
    }

    $gwOutLog = Join-Path $LogDir 'llmgateway.stdout.log'
    $gwErrLog = Join-Path $LogDir 'llmgateway.stderr.log'
    $oaOutLog = Join-Path $LogDir 'orderagent.stdout.log'
    $oaErrLog = Join-Path $LogDir 'orderagent.stderr.log'

    # 1. Start llmGateWay (detached, log-file redirected, NO blocked PIPEs)
    $gwEnv = @{
        'PYTHONUNBUFFERED'       = '1'
        'PYTHONIOENCODING'       = 'utf-8'
        'LLMGATEWAY_CONFIG'      = $gwConfig
        'ORDERAGENT_GATEWAY_KEY' = $gwKey
        'LLM_GATEWAY_API_KEY'    = $stressKey
    }
    if (-not [string]::IsNullOrWhiteSpace($adminKey)) { $gwEnv['LLMGATEWAY_ADMIN_KEY'] = $adminKey }
    if (-not [string]::IsNullOrWhiteSpace($deepKey)) { $gwEnv['DEEP_API_KEY'] = $deepKey }
    if (-not [string]::IsNullOrWhiteSpace($qwenKey)) { $gwEnv['QIWEN_API_KEY'] = $qwenKey }

    Write-Info ("Starting local llmGateWay ({0}) on http://127.0.0.1:{1} ..." -f $gwConfig, $GatewayPort)
    $gwProc = Start-DetachedWithEnv -FilePath $uvExe `
        -ArgumentList @('run', 'llmgateway', 'serve', '--config', $gwConfig, '--host', '127.0.0.1', '--port', "$GatewayPort") `
        -WorkingDirectory $GatewayRepoRoot `
        -StdoutLog $gwOutLog `
        -StderrLog $gwErrLog `
        -EnvOverrides $gwEnv

    $gwHealth = Wait-HttpHealthy -Name 'llmGateWay' -Url ("http://127.0.0.1:{0}/api/health" -f $GatewayPort) -TimeoutSeconds 45 -WatchPid $gwProc.Id
    if (-not $gwHealth.Ok) {
        Write-ErrMsg $gwHealth.Error
        Show-LogTailSafe -Path $gwErrLog -Lines 25
        Stop-ProcessTree -RootPid $gwProc.Id
        exit 1
    }
    Write-Ok ("llmGateWay healthy (PID {0}, http://127.0.0.1:{1})" -f $gwProc.Id, $GatewayPort)

    # 2. Start OrderAgent pointing directly at local llmGateWay via plain HTTP
    $oaEnv = @{
        'PYTHONUNBUFFERED' = '1'
        'PYTHONIOENCODING' = 'utf-8'
        'DEEP_BASE_URL'    = ("http://127.0.0.1:{0}/v1" -f $GatewayPort)
        'DEEP_API_KEY'     = $gwKey
        'DEEP_MODEL'       = $deepModel
    }

    # In mock mode, isolate OrderAgent SQLite databases, logs, and .env loading
    # under runtime/trilogy/orderagent_mock unless the caller explicitly provided overrides.
    if ($Profile -eq 'mock') {
        $mockDbDir = Join-Path $RuntimeDir 'orderagent_mock'
        Ensure-Directory -Path $mockDbDir
        if ([string]::IsNullOrWhiteSpace([System.Environment]::GetEnvironmentVariable('ORDERAGENT_ENV_FILE', 'Process'))) {
            $oaEnv['ORDERAGENT_ENV_FILE'] = 'none'
        }
        if ([string]::IsNullOrWhiteSpace([System.Environment]::GetEnvironmentVariable('AFTER_SALES_DB_PATH', 'Process'))) {
            $oaEnv['AFTER_SALES_DB_PATH'] = Join-Path $mockDbDir 'after_sales.sqlite3'
        }
        if ([string]::IsNullOrWhiteSpace([System.Environment]::GetEnvironmentVariable('EVOLUTION_DB_PATH', 'Process'))) {
            $oaEnv['EVOLUTION_DB_PATH'] = Join-Path $mockDbDir 'evolution\experience.sqlite3'
        }
        if ([string]::IsNullOrWhiteSpace([System.Environment]::GetEnvironmentVariable('EVOLUTION_INTERVAL_SECONDS', 'Process'))) {
            $oaEnv['EVOLUTION_INTERVAL_SECONDS'] = '0'
        }
    } else {
        $optionalLiveKeys = @(
            'RAGFLOW_API_URL',
            'RAGFLOW_API_KEY',
            'RAGFLOW_DATASET_NAME',
            'RAGFLOW_ASSISTANT_NAME',
            'RAGFLOW_QUALITY_THINKING',
            'RAGFLOW_EXPERIENCE_RERANK',
            'QIWEN_API_KEY',
            'QIWEN_BASE_URL',
            'QIANWEN',
            'LANGFUSE_ENABLED',
            'LANGFUSE_SECRET_KEY',
            'LANGFUSE_PUBLIC_KEY',
            'LANGFUSE_BASE_URL',
            'LANGFUSE_CONTENT_ENABLED',
            'EVOLUTION_MIN_USERS',
            'EVOLUTION_INTERVAL_SECONDS',
            'MEMORY_RETENTION_DAYS'
        )
        foreach ($k in $optionalLiveKeys) {
            $v = Get-EffectiveSetting -EnvMap $envMap -Key $k -DefaultValue ''
            if (-not [string]::IsNullOrWhiteSpace($v)) {
                $oaEnv[$k] = $v
            }
        }
    }

    Write-Info ("Starting local OrderAgent on http://127.0.0.1:{0} -> plain HTTP gateway http://127.0.0.1:{1}/v1 ..." -f $OrderAgentPort, $GatewayPort)
    $oaProc = Start-DetachedWithEnv -FilePath $uvExe `
        -ArgumentList @('run', 'orderagent-web', '--port', "$OrderAgentPort") `
        -WorkingDirectory $paths.OrderAgentDir `
        -StdoutLog $oaOutLog `
        -StderrLog $oaErrLog `
        -EnvOverrides $oaEnv

    $oaHealth = Wait-HttpHealthy -Name 'OrderAgent' -Url ("http://127.0.0.1:{0}/api/health" -f $OrderAgentPort) -TimeoutSeconds 45 -WatchPid $oaProc.Id
    if (-not $oaHealth.Ok) {
        Write-ErrMsg $oaHealth.Error
        Show-LogTailSafe -Path $oaErrLog -Lines 25
        Show-LogTailSafe -Path $oaOutLog -Lines 25
        Write-WarnMsg 'Stopping llmGateWay because OrderAgent failed to become healthy...'
        Stop-ProcessTree -RootPid $oaProc.Id
        Stop-ProcessTree -RootPid $gwProc.Id
        exit 1
    }
    Write-Ok ("OrderAgent healthy (PID {0}, http://127.0.0.1:{1})" -f $oaProc.Id, $OrderAgentPort)

    $state = [ordered]@{
        mode            = 'local'
        profile         = $Profile
        started_at      = (Get-Date).ToString('o')
        gateway_pid     = $gwProc.Id
        gateway_port    = $GatewayPort
        gateway_config  = $gwConfig
        orderagent_pid  = $oaProc.Id
        orderagent_port = $OrderAgentPort
        orderagent_dir  = $paths.OrderAgentDir
        log_dir         = $LogDir
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($PidFile, ($state | ConvertTo-Json -Depth 4), $utf8NoBom)

    Show-EndpointsBanner -ActiveMode 'local' -ActiveProfile $Profile -GwPort $GatewayPort -OaPort $OrderAgentPort

    $demoCreds = Join-Path $paths.OrderAgentDir 'runtime\auth\demo_credentials.json'
    if (-not (Test-Path -LiteralPath $demoCreds)) {
        Write-Info 'Tip: To test interactive Mall login, initialize demo accounts once in OrderAgent:'
        Write-Info ("     cd `"{0}`"; uv run orderagent-accounts init --apply" -f $paths.OrderAgentDir)
    }
}

function Invoke-LocalDown {
    $state = Read-LocalPidState
    if ($null -eq $state) {
        Write-WarnMsg "No local PID file found at $PidFile."
        $gwOpen = Test-TcpPortOpen -Port $GatewayPort
        $oaOpen = Test-TcpPortOpen -Port $OrderAgentPort
        if ((-not $gwOpen) -and (-not $oaOpen)) {
            Write-Ok ("Ports {0} and {1} are already free." -f $GatewayPort, $OrderAgentPort)
        } else {
            Write-WarnMsg ("Port status -> :{0} open={1}, :{2} open={3} (not managed by pids.json)." -f $GatewayPort, $gwOpen, $OrderAgentPort, $oaOpen)
        }
        return
    }

    $gwPid = [int]$state.gateway_pid
    $oaPid = [int]$state.orderagent_pid
    $gwPortTracked = [int]$state.gateway_port
    $oaPortTracked = [int]$state.orderagent_port

    Write-Info ("Stopping local OrderAgent (PID {0}) and llmGateWay (PID {1})..." -f $oaPid, $gwPid)
    Stop-ProcessTree -RootPid $oaPid
    Stop-ProcessTree -RootPid $gwPid

    $deadline = (Get-Date).AddSeconds(6)
    while ((Get-Date) -lt $deadline) {
        $gwOpen = Test-TcpPortOpen -Port $gwPortTracked -TimeoutMs 250
        $oaOpen = Test-TcpPortOpen -Port $oaPortTracked -TimeoutMs 250
        if ((-not $gwOpen) -and (-not $oaOpen)) {
            break
        }
        Start-Sleep -Milliseconds 300
    }

    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue

    $gwStillOpen = Test-TcpPortOpen -Port $gwPortTracked -TimeoutMs 250
    $oaStillOpen = Test-TcpPortOpen -Port $oaPortTracked -TimeoutMs 250
    if ((-not $gwStillOpen) -and (-not $oaStillOpen)) {
        Write-Ok ("Stopped cleanly. Ports {0} and {1} are free." -f $gwPortTracked, $oaPortTracked)
    } else {
        Write-WarnMsg ("Processes terminated, but port check reports :{0} open={1}, :{2} open={3}." -f $gwPortTracked, $gwStillOpen, $oaPortTracked, $oaStillOpen)
    }
}

function Show-HttpStatusSummary {
    param(
        [int]$GwPort,
        [int]$OaPort
    )
    $gw = Test-HttpHealth -Url ("http://127.0.0.1:{0}/api/health" -f $GwPort) -TimeoutSec 3
    $oa = Test-HttpHealth -Url ("http://127.0.0.1:{0}/api/health" -f $OaPort) -TimeoutSec 3

    if ($gw.Ok) {
        Write-Ok ("llmGateWay  http://127.0.0.1:{0}/api/health -> HTTP {1}" -f $GwPort, $gw.StatusCode)
    } else {
        Write-WarnMsg ("llmGateWay  http://127.0.0.1:{0}/api/health -> DOWN ({1})" -f $GwPort, $gw.Error)
    }
    if ($oa.Ok) {
        $modelCfg = ''
        $ragMode = ''
        if ($null -ne $oa.Body) {
            if ($null -ne $oa.Body.PSObject.Properties['model_configured']) { $modelCfg = " model_configured=$($oa.Body.model_configured)" }
            if ($null -ne $oa.Body.PSObject.Properties['rag_mode']) { $ragMode = " rag_mode=$($oa.Body.rag_mode)" }
        }
        Write-Ok ("OrderAgent  http://127.0.0.1:{0}/api/health -> HTTP {1}{2}{3}" -f $OaPort, $oa.StatusCode, $modelCfg, $ragMode)
    } else {
        Write-WarnMsg ("OrderAgent  http://127.0.0.1:{0}/api/health -> DOWN ({1})" -f $OaPort, $oa.Error)
    }
}

function Invoke-LocalStatus {
    $state = Read-LocalPidState
    if ($null -ne $state) {
        $gwAlive = Test-ProcessAlive -ProcessId ([int]$state.gateway_pid)
        $oaAlive = Test-ProcessAlive -ProcessId ([int]$state.orderagent_pid)
        Write-Info ("PID State ({0}): profile={1}, started={2}" -f $PidFile, $state.profile, $state.started_at)
        Write-Host ("  llmGateWay PID {0} (port {1}): alive={2}" -f $state.gateway_pid, $state.gateway_port, $gwAlive)
        Write-Host ("  OrderAgent PID {0} (port {1}): alive={2}" -f $state.orderagent_pid, $state.orderagent_port, $oaAlive)
        Show-HttpStatusSummary -GwPort ([int]$state.gateway_port) -OaPort ([int]$state.orderagent_port)
    } else {
        Write-Info 'No active runtime/trilogy/pids.json found; probing default ports:'
        Show-HttpStatusSummary -GwPort $GatewayPort -OaPort $OrderAgentPort
    }
}

function Invoke-LocalLogs {
    if (-not (Test-Path -LiteralPath $LogDir)) {
        Write-WarnMsg "No local log directory found at $LogDir."
        return
    }
    $targets = @()
    if ($Service -eq 'all' -or $Service -eq 'llmgateway') {
        $targets += (Join-Path $LogDir 'llmgateway.stdout.log')
        $targets += (Join-Path $LogDir 'llmgateway.stderr.log')
    }
    if ($Service -eq 'all' -or $Service -eq 'orderagent') {
        $targets += (Join-Path $LogDir 'orderagent.stdout.log')
        $targets += (Join-Path $LogDir 'orderagent.stderr.log')
    }

    if ($Follow) {
        if ($Service -eq 'all') {
            Write-WarnMsg 'Specify -Service llmgateway or -Service orderagent with -Follow in local mode.'
            return
        }
        $followFile = Join-Path $LogDir ("{0}.stderr.log" -f $Service)
        if (-not (Test-Path -LiteralPath $followFile)) {
            $followFile = Join-Path $LogDir ("{0}.stdout.log" -f $Service)
        }
        Write-Info "Following $followFile (Ctrl+C to stop)..."
        Get-Content -LiteralPath $followFile -Tail $Tail -Wait
        return
    }

    foreach ($f in $targets) {
        if (Test-Path -LiteralPath $f) {
            Show-LogTailSafe -Path $f -Lines $Tail
        }
    }
}

# ---------------------------------------------------------------------------
# Action: smoke (works in both docker and local modes)
# ---------------------------------------------------------------------------
function Invoke-SmokeCheck {
    $envMap = Read-DotEnvFile -Path $EnvFile
    $paths = Get-ResolvedRepoPaths -EnvMap $envMap
    $gwKey = Get-EffectiveSetting -EnvMap $envMap -Key 'ORDERAGENT_GATEWAY_KEY' -DefaultValue 'gw-orderagent-demo'
    $stressKey = Get-EffectiveSetting -EnvMap $envMap -Key 'LLM_GATEWAY_API_KEY' -DefaultValue 'gw-agentstress-demo'
    $deepModel = Get-EffectiveSetting -EnvMap $envMap -Key 'DEEP_MODEL' -DefaultValue 'deepseek-v4-flash'

    $activeGwPort = $GatewayPort
    $activeOaPort = $OrderAgentPort
    if ($Mode -eq 'local') {
        $localState = Read-LocalPidState
        if ($null -ne $localState) {
            if (-not $PSBoundParameters.ContainsKey('GatewayPort') -and $null -ne $localState.gateway_port) {
                $activeGwPort = [int]$localState.gateway_port
            }
            if (-not $PSBoundParameters.ContainsKey('OrderAgentPort') -and $null -ne $localState.orderagent_port) {
                $activeOaPort = [int]$localState.orderagent_port
            }
        }
    }

    $failures = 0
    Write-Info ("Running tri-project smoke checks (Mode: {0}, Gateway: :{1}, OrderAgent: :{2})..." -f $Mode, $activeGwPort, $activeOaPort)

    # 1. Gateway health
    $gwHealth = Test-HttpHealth -Url ("http://127.0.0.1:{0}/api/health" -f $activeGwPort) -TimeoutSec 5
    if ($gwHealth.Ok) {
        Write-Ok ("1/5 llmGateWay /api/health -> HTTP {0}" -f $gwHealth.StatusCode)
    } else {
        Write-ErrMsg ("1/5 llmGateWay /api/health FAILED: {0}" -f $gwHealth.Error)
        $failures++
    }

    # 2. Gateway Dashboard & Prometheus Metrics
    $dashOk = (Test-HttpHealth -Url ("http://127.0.0.1:{0}/dashboard" -f $activeGwPort) -TimeoutSec 5).Ok
    $metricsOk = (Test-HttpHealth -Url ("http://127.0.0.1:{0}/metrics" -f $activeGwPort) -TimeoutSec 5).Ok
    if ($dashOk -and $metricsOk) {
        Write-Ok '2/5 llmGateWay /dashboard & /metrics -> HTTP 200'
    } else {
        Write-ErrMsg ("2/5 llmGateWay observability FAILED (dashboard={0}, metrics={1})" -f $dashOk, $metricsOk)
        $failures++
    }

    # 3. OrderAgent health & catalog
    $oaHealth = Test-HttpHealth -Url ("http://127.0.0.1:{0}/api/health" -f $activeOaPort) -TimeoutSec 5
    $oaCatalog = Test-HttpHealth -Url ("http://127.0.0.1:{0}/api/catalog" -f $activeOaPort) -TimeoutSec 5
    if ($oaHealth.Ok -and $oaCatalog.Ok) {
        $itemCount = 0
        if ($null -ne $oaCatalog.Body -and $null -ne $oaCatalog.Body.PSObject.Properties['items']) {
            $itemCount = @($oaCatalog.Body.items).Count
        }
        $modelConfigured = $false
        if ($null -ne $oaHealth.Body -and $null -ne $oaHealth.Body.PSObject.Properties['model_configured']) {
            $modelConfigured = [bool]$oaHealth.Body.model_configured
        }
        Write-Ok ("3/5 OrderAgent /api/health & /api/catalog -> HTTP 200 (items={0}, model_configured={1})" -f $itemCount, $modelConfigured)
    } else {
        Write-ErrMsg ("3/5 OrderAgent probe FAILED (health={0}, catalog={1})" -f $oaHealth.Ok, $oaCatalog.Ok)
        $failures++
    }

    # 4. End-to-end OpenAI chat completion through llmGateWay
    try {
        $chatUrl = "http://127.0.0.1:{0}/v1/chat/completions" -f $activeGwPort
        $reqBody = @{
            model       = $deepModel
            temperature = 0.0
            max_tokens  = 32
            messages    = @(
                @{
                    role    = 'user'
                    content = 'Smoke check: confirm gateway connectivity in one short sentence.'
                }
            )
        } | ConvertTo-Json -Depth 6 -Compress
        $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes($reqBody)
        $headers = @{
            'Authorization' = "Bearer $gwKey"
        }
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $chatResp = Invoke-WebRequest -Uri $chatUrl `
            -Method Post `
            -Headers $headers `
            -ContentType 'application/json; charset=utf-8' `
            -Body $bodyBytes `
            -UseBasicParsing `
            -TimeoutSec 30 `
            -ErrorAction Stop
        $sw.Stop()
        $parsed = $chatResp.Content | ConvertFrom-Json
        $replyText = ''
        if ($null -ne $parsed.choices -and $parsed.choices.Count -gt 0) {
            $replyText = [string]$parsed.choices[0].message.content
        }
        $providerHdr = $chatResp.Headers['X-Gateway-Provider']
        $cacheHdr = $chatResp.Headers['X-Gateway-Cache']
        if ($chatResp.StatusCode -eq 200 -and -not [string]::IsNullOrWhiteSpace($replyText)) {
            Write-Ok ("4/5 Gateway /v1/chat/completions -> HTTP 200 in {0}ms (model={1}, provider={2}, cache={3})" -f $sw.ElapsedMilliseconds, $deepModel, $providerHdr, $cacheHdr)
        } else {
            Write-ErrMsg '4/5 Gateway /v1/chat/completions returned empty content.'
            $failures++
        }
    } catch {
        Write-ErrMsg ("4/5 Gateway /v1/chat/completions FAILED: {0}" -f $_.Exception.Message)
        $failures++
    }

    # 5. Optional agentStress smoke preset
    if ($WithStress) {
        if ($Mode -eq 'docker') {
            Assert-DockerDaemonReady
            $presetToRun = if (-not [string]::IsNullOrWhiteSpace($StressPreset)) { $StressPreset } else { 'presets/trilogy_docker_smoke.yaml' }
            Write-Info ("5/5 Running Docker agentStress preset: {0} ..." -f $presetToRun)
            $dockerStressArgs = @(
                '--profile', 'stress', 'run', '--rm', 'agentstress',
                'run', $presetToRun, '--fail-on-slo', '--no-progress'
            )
            if ($presetToRun -like '*gateway*') {
                $dockerStressArgs += @('--url', 'http://llmgateway:9000')
            } elseif ($presetToRun -like '*local_smoke*' -or $presetToRun -like '*orderagent*') {
                $dockerStressArgs += @('--url', 'http://orderagent:8000')
            }
            $code = Invoke-DockerComposeWithProfileEnv -EnvMap $envMap -ComposeSubArgs $dockerStressArgs
            if ($code -eq 0) {
                Write-Ok ("5/5 Docker agentStress smoke PASSED ({0})" -f $presetToRun)
            } else {
                Write-ErrMsg ("5/5 Docker agentStress smoke FAILED (exit code {0})" -f $code)
                $failures++
            }
        } else {
            if (-not (Test-Path -LiteralPath $paths.AgentStressDir)) {
                Write-WarnMsg ("5/5 Skipping agentStress: directory not found at {0}" -f $paths.AgentStressDir)
            } else {
                $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
                if ($null -eq $uvCmd) {
                    Write-ErrMsg '5/5 uv not found in PATH for local agentStress run.'
                    $failures++
                } else {
                    $presetToRun = if (-not [string]::IsNullOrWhiteSpace($StressPreset)) { $StressPreset } else { 'presets/trilogy_local_smoke.yaml' }
                    $presetFullPath = Join-Path $paths.AgentStressDir ($presetToRun.Replace('/', '\'))
                    if (-not (Test-Path -LiteralPath $presetFullPath)) {
                        Write-WarnMsg ("Preset not found ({0}); falling back to presets/orderagent_smoke.yaml" -f $presetToRun)
                        $presetToRun = 'presets/orderagent_smoke.yaml'
                    }
                    Write-Info ("5/5 Running local agentStress preset: {0} ..." -f $presetToRun)
                    $prevStressKey = [System.Environment]::GetEnvironmentVariable('LLM_GATEWAY_API_KEY', 'Process')
                    [System.Environment]::SetEnvironmentVariable('LLM_GATEWAY_API_KEY', $stressKey, 'Process')
                    Push-Location $paths.AgentStressDir
                    try {
                        $stressArgs = @('run', 'agentstress', 'run', $presetToRun, '--fail-on-slo', '--no-progress')
                        if ($presetToRun -like '*local_smoke*' -or $presetToRun -like '*orderagent*') {
                            $stressArgs += @('--url', ("http://127.0.0.1:{0}" -f $activeOaPort))
                            $isMockStack = ($Profile -eq 'mock') -or ($null -ne $localState -and $localState.profile -eq 'mock')
                            if ($isMockStack) {
                                $mockLogsDir = Join-Path $RuntimeDir 'orderagent_mock\logs'
                                if (Test-Path -LiteralPath $mockLogsDir) {
                                    $stressArgs += @('--log-dir', $mockLogsDir)
                                }
                            }
                        } elseif ($presetToRun -like '*gateway*') {
                            $stressArgs += @('--url', ("http://127.0.0.1:{0}" -f $activeGwPort))
                        }
                        $code = Invoke-NativeStream -FilePath $uvCmd.Source -Arguments $stressArgs
                        if ($code -eq 0) {
                            Write-Ok ("5/5 Local agentStress smoke PASSED ({0})" -f $presetToRun)
                        } else {
                            Write-ErrMsg ("5/5 Local agentStress smoke FAILED (exit code {0})" -f $code)
                            $failures++
                        }
                    } finally {
                        Pop-Location
                        [System.Environment]::SetEnvironmentVariable('LLM_GATEWAY_API_KEY', $prevStressKey, 'Process')
                    }
                }
            }
        }
    } else {
        Write-Info '5/5 agentStress smoke skipped (pass -WithStress to also run the agentStress smoke preset).'
    }

    if ($failures -gt 0) {
        Write-ErrMsg ("Smoke verification completed with {0} failure(s)." -f $failures)
        exit 1
    }
    Write-Ok 'All smoke checks PASSED.'
}

# ---------------------------------------------------------------------------
# Entrypoint Dispatch
# ---------------------------------------------------------------------------
if ($Action -eq 'init-env') {
    Invoke-InitEnv
    exit 0
}

if ($Action -eq 'smoke') {
    Invoke-SmokeCheck
    exit 0
}

if ($Mode -eq 'docker') {
    Invoke-DockerAction
    exit 0
}

switch ($Action) {
    'up'     { Invoke-LocalUp }
    'down'   { Invoke-LocalDown }
    'status' { Invoke-LocalStatus }
    'logs'   { Invoke-LocalLogs }
}
exit 0
