# Shared by shortcut installation and the one-shot status console.
$ServiceRoles = 'Watchdog', 'Trader', 'Dashboard'
$ServiceTool = Join-Path ([Environment]::SystemDirectory) 'sc.exe'

function Get-ShortcutShell([string]$ShellRoot, [string]$LocalData) {
    if ($ShellRoot -match '(^|[\\/])WindowsApps([\\/]|$)') {
        if ($LocalData) {
            $aliasPath = Join-Path $LocalData 'Microsoft\WindowsApps\pwsh.exe'
            if (Test-Path -LiteralPath $aliasPath -PathType Leaf) { return $aliasPath }
        }
        throw 'Windows 설정의 앱 실행 별칭에서 pwsh.exe를 켠 뒤 바로가기를 다시 설치하세요.'
    }
    return Join-Path $ShellRoot 'pwsh.exe'
}

function Test-ServiceArguments([string]$Actual, [string]$Expected, [string]$Config) {
    # Only the config path is case-insensitive. Keep role, switches, account and quoting exact.
    if (!$Config -or $Actual.Length -ne $Expected.Length) { return $false }
    $offset = $Expected.IndexOf($Config, [StringComparison]::OrdinalIgnoreCase)
    if ($offset -lt 0) { return $false }
    $end = $offset + $Config.Length
    return ($Actual.Substring(0, $offset) -ceq $Expected.Substring(0, $offset) -and
        $Actual.Substring($offset, $Config.Length).Equals($Config, [StringComparison]::OrdinalIgnoreCase) -and
        $Actual.Substring($end) -ceq $Expected.Substring($end))
}

function Read-Inspection($Plan, [switch]$Query) {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    if (([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw '바로가기 관리는 일반 사용자 권한으로 실행하세요.'
    }
    if ((Get-FileHash -LiteralPath $Plan.Config).Hash -ne $Plan.Hash) {
        throw '설정 변경 감지. 환경을 확인하고 바로가기를 다시 설치하세요.'
    }
    $extra = @()
    if ($Query) { $extra += '--query' }
    $result = & $Plan.Python -I -m richletsgo_watchdog.inspection $Plan.Config $Plan.Environment $Plan.Account @extra 2>$null
    if ($LASTEXITCODE -ne 0) { throw '환경·필수 설정·운영 패키지를 확인하세요.' }
    return ($result | ConvertFrom-Json)
}

function Read-ServiceRecord($Plan, $Report, [string]$Role) {
    $name = "RichLetsGo-$Role"
    $key = "HKLM:\SYSTEM\CurrentControlSet\Services\$name"
    if (!(Test-Path -LiteralPath $key)) { return $null }
    $registered = Get-Service -Name $name -ErrorAction Stop
    $service = Get-ItemProperty -LiteralPath $key
    $nssm = Get-ItemProperty -LiteralPath "$key\Parameters"
    if ($nssm.Application -ne $Plan.Python -or
        !(Test-ServiceArguments $nssm.AppParameters $Report.roles.$Role.arguments $Plan.Config) -or
        $nssm.AppDirectory -ne (Split-Path -Parent $Plan.Config) -or
        $service.ImagePath.Trim('"') -ne $Plan.Nssm) {
        throw '서비스 등록 정보가 다릅니다.'
    }
    $acl = & $ServiceTool sdshow $name
    if ($LASTEXITCODE -ne 0) { throw '서비스 권한 미확인' }
    return [pscustomobject]@{
        Status = [string]$registered.Status
        Startup = $service.Start
        Owner = $service.ObjectName
        Security = ($acl -join '').Trim()
    }
}

function Get-VerifiedState($Plan, $Report, $Role) {
    $current = Read-ServiceRecord $Plan $Report $Role
    $saved = $Plan.Services.$Role
    if (!$current -and !$saved) { return '미설치' }
    if (!$current -or !$saved -or $current.Startup -ne $saved.Startup -or
        $current.Owner -ne $saved.Owner -or $current.Security -cne $saved.Security) {
        throw '등록·계정·시작 유형·권한 변경 감지'
    }
    if ($current.Startup -eq 4) { return 'Disabled' }
    return $current.Status
}

function Assert-ProtectedPath([string]$Path) {
    # Conservative allowlist for local deployments. Also check parent replacement.
    $trusted = @('S-1-5-18', 'S-1-5-32-544',
        'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.FullName -notmatch '^[a-z]:\\') { throw '로컬 경로만 허용합니다.' }
    $sid = [Security.Principal.SecurityIdentifier]
    $first = $true
    while ($item) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '링크 경로 거부' }
        $acl = Get-Acl -LiteralPath $item.FullName
        if ($acl.GetOwner($sid).Value -notin $trusted -or !$acl.AreAccessRulesCanonical) {
            throw '경로 소유자 또는 권한 확인 필요'
        }
        $mask = [Security.AccessControl.FileSystemRights]'Delete,DeleteSubdirectoriesAndFiles,ChangePermissions,TakeOwnership'
        if ($first) { $mask = $mask -bor [Security.AccessControl.FileSystemRights]::Write }
        foreach ($rule in $acl.GetAccessRules($true, $true, $sid)) {
            if ($rule.AccessControlType -eq 'Allow' -and
                !($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -and
                $rule.IdentityReference.Value -notin $trusted -and ($rule.FileSystemRights -band $mask)) {
                throw '일반 사용자 쓰기 권한이 있어 승격하지 않습니다.'
            }
        }
        $item = if ($item.PSIsContainer) { $item.Parent } else { $item.Directory }
        $first = $false
    }
}

function Request-ServiceStart($Plan, $Report, [ValidateSet('Watchdog','Trader','Dashboard')]$Role) {
    $name = "RichLetsGo-$Role"
    $PSNativeCommandUseErrorActionPreference = $false
    & $ServiceTool start $name *> $null
    $code = $LASTEXITCODE
    if ($code -eq 0) { return }
    if ($code -ne 5) { throw "Windows 서비스 시작 실패 (오류 $code). 서비스 관리 창에서 확인하세요." }
    # UAC only runs the system SCM client. Never elevate this script or Python.
    $venv = Split-Path -Parent (Split-Path -Parent $Plan.Python)
    $cfg = Join-Path $venv 'pyvenv.cfg'
    try {
        foreach ($path in @($ServiceTool, $Plan.Nssm, $Plan.Python, $Plan.Config,
                             $venv, $cfg, (Join-Path $venv 'Lib\site-packages'),
                             (Split-Path -Parent $Plan.Config), (Split-Path -Parent $Plan.Python))) {
            Assert-ProtectedPath $path
        }
        $homes = @(Get-Content -LiteralPath $cfg -Encoding utf8 | Where-Object { $_ -match '^\s*home\s*=' })
        if ($homes.Count -ne 1) { throw '기본 Python 확인 실패' }
        $base = ($homes[0] -split '=', 2)[1].Trim()
        if ($base -notmatch '^[a-z]:\\' -or $base.Substring(2).Contains(':')) { throw '기본 Python 경로 오류' }
        Assert-ProtectedPath $base
        Assert-ProtectedPath (Join-Path $base 'python.exe')
    } catch {
        throw '사용자 소유 또는 권한 미확인 경로가 있어 승격하지 않습니다. 서비스 관리 창에서 확인 후 시작하세요.'
    }
    if ((Get-FileHash -LiteralPath $Plan.Config).Hash -ne $Plan.Hash -or
        (Get-VerifiedState $Plan $Report $Role) -ne 'Stopped') { throw '등록 변경' }
    try {
        $process = Start-Process -FilePath $ServiceTool -ArgumentList @('start', $name) -Verb RunAs -WindowStyle Hidden -PassThru -Wait
    } catch { throw '관리자 승인 취소 또는 요청 실패. 자동 재시도하지 않습니다.' }
    if ($process.ExitCode -ne 0) { throw '승격 시작 실패' }
}

function Invoke-Selection($Plan, [ValidateSet('Watchdog','Trader','Dashboard')]$Role,
                          [ValidateSet('start','stop','open')]$Action) {
    if ($Plan.Environment -cnotin 'demo','live') { throw '환경 오류' }
    if ($Action -ne 'start' -and $Role -ne 'Dashboard') { throw '화면만 열거나 중지할 수 있습니다.' }
    if ($Action -eq 'start' -and $Role -eq 'Trader' -and $Plan.Environment -ne 'demo') {
        throw '현재 Trader는 demo 전용입니다.'
    }
    if ($Action -ne 'open') {
        $answer = Read-Host "[$($Plan.Environment)] RichLetsGo-$Role $Action 진행 시 Y"
        if ($answer -cne 'Y') { return }
    }
    $report = Read-Inspection $Plan
    $state = Get-VerifiedState $Plan $report $Role
    if ($Action -eq 'start') {
        $item = $report.roles.$Role
        if ($state -eq '미설치') { throw '설치되지 않은 서비스입니다.' }
        if ($state -eq 'Disabled') { throw '사용 안 함으로 설정된 서비스입니다.' }
        if ($state -ne 'Stopped') { throw '중지 상태가 아니므로 시작하지 않습니다.' }
        if ($item.blocked -ne $false) { throw '재시작 차단 또는 시작 기록 오류입니다.' }
        if ($item.missing.Count) { throw '위에 표시된 자격 증명을 확인하세요.' }
        Request-ServiceStart $Plan $report $Role
        return
    }
    if ($state -ne 'Running') { throw '화면 실행 상태를 확인하세요.' }
    if ($Action -eq 'stop') {
        & $ServiceTool stop RichLetsGo-Dashboard *> $null
        if ($LASTEXITCODE -ne 0) { throw '화면 중지 권한 또는 상태를 확인하세요.' }
    } else {
        Start-Process -FilePath "http://127.0.0.1:$([int]$report.dashboard)/"
    }
}
