# Shared by shortcut installation and the one-shot status console.
$ServiceRoles = 'Watchdog', 'Trader', 'Dashboard'
$ServiceTool = Join-Path ([Environment]::SystemDirectory) 'sc.exe'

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
        $nssm.AppParameters -cne $Report.roles.$Role.arguments -or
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
    if ($code -ne 5) { throw '시작 실패' }
    # UAC only runs the system SCM client. Never elevate this script or Python.
    $venv = Split-Path -Parent (Split-Path -Parent $Plan.Python)
    foreach ($path in @($ServiceTool, $Plan.Nssm, $Plan.Python, $Plan.Config,
                         $venv, (Join-Path $venv 'pyvenv.cfg'), (Join-Path $venv 'Lib\site-packages'),
                         (Split-Path -Parent $Plan.Config), (Split-Path -Parent $Plan.Python))) {
        Assert-ProtectedPath $path
    }
    if ((Get-FileHash -LiteralPath $Plan.Config).Hash -ne $Plan.Hash -or
        (Get-VerifiedState $Plan $Report $Role) -ne 'Stopped') { throw '등록 변경' }
    $process = Start-Process -FilePath $ServiceTool -ArgumentList @('start', $name) -Verb RunAs -WindowStyle Hidden -PassThru -Wait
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
        if ($state -ne 'Stopped' -or $item.blocked -ne $false -or $item.missing.Count) {
            throw '실행 상태·재시작 제한·자격 증명을 확인하세요.'
        }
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
