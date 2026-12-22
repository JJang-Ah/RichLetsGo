param($Folder)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../ops/windows/roles.ps1"
. "$PSScriptRoot/../ops/windows/management.ps1"
function Assert-Result($Value) { if (!$Value) { throw "Assertion failed at $($MyInvocation.ScriptLineNumber)" } }
function Assert-Rejected([scriptblock]$Call, [string]$Reason='*') {
    try { & $Call } catch {
        if ($_.Exception.Message -notlike $Reason) { throw }
        return
    }
    throw "Expected refusal at $($MyInvocation.ScriptLineNumber)"
}
foreach ($file in Get-ChildItem "$PSScriptRoot/../ops/windows/*.ps1") {
    $errors = $null
    $null = [Management.Automation.Language.Parser]::ParseFile($file.FullName,[ref]$null,[ref]$errors)
    Assert-Result (!$errors)
}
$store = Join-Path $Folder 'WindowsApps\Microsoft.PowerShell_7.7.1.0_x64'
$aliasPath = Join-Path $Folder 'Microsoft\WindowsApps\pwsh.exe'
Assert-Rejected { Get-ShortcutShell $store $Folder } '*별칭*'
New-Item -ItemType File -Path $aliasPath -Force | Out-Null
Assert-Result ((Get-ShortcutShell $store $Folder) -eq $aliasPath)
Assert-Result ((Get-ShortcutShell $Folder $Folder) -eq (Join-Path $Folder 'pwsh.exe'))
$config = Join-Path $Folder 'Settings Demo.toml'
$expected = '-m richletsgo_watchdog.service Trader --config "' + $config + '" --account TestId'
Assert-Result (Test-ServiceArguments ($expected.Replace($config, $config.ToUpperInvariant())) $expected $config)
Assert-Result (!(Test-ServiceArguments ($expected.Replace('TestId','testid')) $expected $config))
Assert-Result (!(Test-ServiceArguments ($expected.Replace('Demo','Live')) $expected $config))
$deploy = Join-Path $Folder 'missing'
Assert-Result (((Get-InstallationRoles $deploy 'must not run') -join ',') -eq 'Trader,Watchdog')
$stub = Join-Path $Folder 'python.ps1'
Set-Content -LiteralPath $stub -Value 'if ($args[0] -ne "-I" -or $args[2] -notlike "*richletsgo_dashboard.app*") {throw "bad probe"}; $global:LASTEXITCODE = $global:probe'
$global:probe = 1
$global:installed = 0
Assert-Rejected { foreach ($role in (Get-InstallationRoles $Folder $stub)) { $global:installed++ } }
Assert-Result ($global:installed -eq 0)
$global:probe = 0
Assert-Result ((Get-InstallationRoles $Folder $stub).Count -eq 3)
Assert-Result ((Get-StartupMode Dashboard $false) -eq 'SERVICE_DEMAND_START')
Assert-Result ((Get-StartupMode Dashboard $true) -eq 'SERVICE_AUTO_START')
Assert-Result ((Get-StartupMode Trader $false) -eq 'SERVICE_AUTO_START')

$ServiceTool = Join-Path $Folder 'fake-sc.ps1'
Set-Content -LiteralPath $ServiceTool -Value '$global:calls += ($args -join " "); $global:LASTEXITCODE = $global:code'
$global:code = 0
$global:calls = @()
$record = @{ Status='Stopped'; Startup=3; Owner='demo'; Security='fixed' }
$plan = @{ Environment='demo'; Config=$stub; Hash=(Get-FileHash $stub).Hash
           Services=@{Trader=$record.Clone(); Dashboard=$record.Clone()} }
$item = @{blocked=$false; missing=@()}
function Read-Inspection { return @{roles=@{Trader=$item;Dashboard=$item};dashboard=9999} }
function Read-ServiceRecord { return $record }
function Read-Host { return $answer }
function Assert-ProtectedPath($Path) { if (!$protected -or $Path -eq $unsafe) {throw 'untrusted'} }
function Start-Process { param($FilePath,$ArgumentList,$Verb,$WindowStyle,[switch]$PassThru,[switch]$Wait) $global:calls += "$FilePath $ArgumentList $Verb"; throw 'UAC cancelled' }
$answer = 'N'
Invoke-Selection $plan Trader start
$answer = 'Y'
Assert-Rejected { Invoke-Selection $plan Trader stop }
$plan.Environment = 'live'
Assert-Rejected { Invoke-Selection $plan Trader start }
$plan.Environment = 'demo'
foreach ($state in 'Running','StartPending','Paused','StopPending') {
    $record.Status = $state
    Assert-Rejected { Invoke-Selection $plan Trader start }
}
$record.Status = 'Stopped'
$record.Startup = 4
Assert-Rejected { Invoke-Selection $plan Trader start }
$record.Startup = 3
$item.blocked = $true
Assert-Rejected { Invoke-Selection $plan Trader start }
$item.blocked = $false
$item.missing = @('missing')
Assert-Rejected { Invoke-Selection $plan Trader start }
$item.missing = @()
$record.Security = 'changed'
Assert-Rejected { Invoke-Selection $plan Trader start }
$record.Security = 'fixed'
Assert-Result (!$global:calls.Count)
Invoke-Selection $plan Trader start
$record.Status = 'Running'
Assert-Rejected { Invoke-Selection $plan Trader start }
Invoke-Selection $plan Dashboard stop
Assert-Result (($global:calls -join ',') -eq 'start RichLetsGo-Trader,stop RichLetsGo-Dashboard')
$record.Status = 'Stopped'
$global:code = 5
$plan.Python = Join-Path $Folder 'Scripts\python.exe'
$plan.Nssm = Join-Path $Folder 'nssm.exe'
$protected = $false
Assert-Rejected { Invoke-Selection $plan Trader start } '*서비스 관리 창*'
Assert-Result ($global:calls.Count -eq 3)
$protected = $true
$cfg = Join-Path $Folder 'pyvenv.cfg'
$baseDir = Join-Path $Folder 'Base Python'
Set-Content -LiteralPath $cfg -Value "home = $baseDir"
$unsafe = Join-Path $baseDir 'python.exe'
Assert-Rejected { Invoke-Selection $plan Trader start } '*서비스 관리 창*'
Assert-Result ($global:calls.Count -eq 4)
$unsafe = $null
Assert-Rejected { Invoke-Selection $plan Trader start } '*관리자 승인 취소*'
Assert-Result ($global:calls.Count -eq 6 -and $global:calls[-1] -like '*start RichLetsGo-Trader*RunAs*')
$record = $null
$plan.Services.Dashboard = $null
Assert-Rejected { Invoke-Selection $plan Dashboard start } '*설치되지*'
Assert-Result ($global:calls.Count -eq 6)
