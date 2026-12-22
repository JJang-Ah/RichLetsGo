#requires -Version 7.3
[CmdletBinding(DefaultParameterSetName='Install')]
param(
    [Parameter(Mandatory)][string]$Link,
    [Parameter(Mandatory,ParameterSetName='Install')][string]$Python,
    [Parameter(Mandatory,ParameterSetName='Install')][string]$Config,
    [Parameter(Mandatory,ParameterSetName='Install')][string]$Nssm,
    [Parameter(Mandatory,ParameterSetName='Install')][string]$Account,
    [Parameter(Mandatory,ParameterSetName='Install')][ValidateSet('demo','live')][string]$Environment,
    [Parameter(Mandatory,ParameterSetName='Remove')][switch]$Remove
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/management.ps1"
$Link = [IO.Path]::GetFullPath($Link)
if (!$Link.EndsWith('.lnk') -or $Link.Contains('"')) { throw '새 .lnk 파일 경로가 필요합니다.' }
$record = "$Link.json"
if ($Remove) {
    $plan = Get-Content -LiteralPath $record -Raw | ConvertFrom-Json
    if ($plan.Link -ne $Link -or !$plan.LinkHash -or
        (Get-FileHash -LiteralPath $Link).Hash -ne $plan.LinkHash) {
        throw '바로가기가 변경되어 보존합니다.'
    }
    try {
        $report = Read-Inspection $plan
        foreach ($role in $ServiceRoles) { $null = Get-VerifiedState $plan $report $role }
    } catch { Write-Warning '등록 또는 설정 변경·조회 실패. 서비스 설정은 그대로 둡니다.' }
    Remove-Item -LiteralPath $Link
    Remove-Item -LiteralPath $record
    return
}
if ((Test-Path -LiteralPath $Link) -or (Test-Path -LiteralPath $record)) {
    throw '기존 바로가기나 기록을 덮어쓰지 않습니다.'
}
$target = Get-ShortcutShell $PSHOME $env:LOCALAPPDATA
$plan = @{
    Link = $Link
    Python = (Resolve-Path -LiteralPath $Python).Path
    Nssm = (Resolve-Path -LiteralPath $Nssm).Path
    Config = (Resolve-Path -LiteralPath $Config).Path
    Hash = (Get-FileHash -LiteralPath $Config).Hash
    Environment = $Environment.ToLowerInvariant()
    Account = $Account
    Services = @{}
}
$report = Read-Inspection $plan
foreach ($role in $ServiceRoles) {
    $plan.Services[$role] = Read-ServiceRecord $plan $report $role
    if (!$plan.Services[$role] -and $role -ne 'Dashboard') { throw "$role 등록을 확인하세요." }
}
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($Link)
$shortcut.TargetPath = $target
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.Arguments = '-NoProfile -File "' + $PSScriptRoot + '\status.ps1" -Record "' + $record + '"'
$shortcut.Description = "RichLetsGo $Environment 상태 확인"
$shortcut.Save()
$plan.LinkHash = (Get-FileHash -LiteralPath $Link).Hash
$plan | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $record -Encoding utf8NoBOM
Write-Host '바로가기 생성 완료. 서비스와 시작 유형·권한은 바꾸지 않았습니다.'
