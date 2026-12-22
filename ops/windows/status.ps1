#requires -Version 7.3
param([Parameter(Mandatory)][string]$Record)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/management.ps1"
try {
    $plan = Get-Content -LiteralPath $Record -Raw | ConvertFrom-Json
    if ($plan.Environment -cnotin 'demo','live') { throw '환경 오류' }
    while ($true) {
        Write-Host "`n[$($plan.Environment)] RichLetsGo · 현재 상태 $(Get-Date -Format T)"
        $report = Read-Inspection $plan
        $states = @{}
        foreach ($role in $ServiceRoles) {
            try { $states[$role] = Get-VerifiedState $plan $report $role }
            catch { $states[$role] = '미확인' }
            $names = @{Running='실행 중'; Stopped='중지됨'; Disabled='사용 안 함'; StartPending='시작 중'; StopPending='중지 중'}
            $display = $names[$states[$role]] ?? $states[$role]
            Write-Host "$role 서비스  $display"
            $item = $report.roles.$role
            if ($item.blocked) { Write-Host "$role 재시작 차단 또는 기록 오류" }
            if ($states[$role] -ne '미설치' -and $item.missing.Count) {
                Write-Host "  자격 증명 확인 필요  $($item.missing -join ', ')"
            }
        }
        if ($states.Trader -eq 'Running') { $report = Read-Inspection $plan -Query }
        Write-Host $report.status
        Write-Host '서비스를 종료하면 감시·보호가 끊길 수 있습니다. 신규 진입만 막으려면 /pause를 사용하세요.'
        Write-Host '종료 절차는 ops/windows/README.md 참고. 이 창과 브라우저를 닫아도 서비스는 계속됩니다.'
        Write-Host '1 감시 시작   2 Trader 시작   3 화면 시작   4 화면 열기   5 화면 중지   6 경로   Enter 갱신   Q 종료'
        $choice = Read-Host '선택'
        if ($choice -eq 'q') { break }
        try {
            switch ($choice) {
                '1' { Invoke-Selection $plan Watchdog start }
                '2' { Invoke-Selection $plan Trader start }
                '3' { Invoke-Selection $plan Dashboard start }
                '4' { Invoke-Selection $plan Dashboard open }
                '5' { Invoke-Selection $plan Dashboard stop }
                '6' {
                    Write-Host "설정  $($plan.Config)"
                    Write-Host 'DB · 상태 · 로그 · 백업 · 보호 저널 순서'
                    $report.paths | ForEach-Object { Write-Host $_ }
                }
            }
        } catch [System.Management.Automation.RuntimeException] {
            if ($_.Exception.WasThrownFromThrowStatement) { Write-Warning $_.Exception.Message }
            else { Write-Warning '서비스 요청 실패. 등록 상태와 권한을 확인하세요.' }
        } catch { Write-Warning '서비스 요청 실패. 등록 상태와 권한을 확인하세요.' }
    }
} catch {
    Write-Warning '상태 미확인. 환경·설정 변경·운영 패키지와 바로가기 기록을 확인하세요.'
    $null = Read-Host 'Enter 종료'
}
