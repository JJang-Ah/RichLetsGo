function Get-InstallationRoles([string]$DashboardPath, [string]$Python) {
    if (!$DashboardPath -or !(Test-Path -LiteralPath $DashboardPath)) {
        Write-Host '화면 경로가 없어 Dashboard만 건너뜁니다.'
        return 'Trader', 'Watchdog'
    }
    $PSNativeCommandUseErrorActionPreference = $false
    & $Python -I -c 'import jinja2, python_multipart, richletsgo_dashboard.app' *> $null
    if ($LASTEXITCODE -ne 0) {
        throw '화면 의존성 확인 실패. 서비스 Python에 .[dashboard]를 설치하세요.'
    }
    return 'Trader', 'Watchdog', 'Dashboard'
}

function Get-StartupMode([string]$Role, [bool]$DashboardAutoStart) {
    if ($Role -eq 'Dashboard' -and !$DashboardAutoStart) { return 'SERVICE_DEMAND_START' }
    return 'SERVICE_AUTO_START'
}
