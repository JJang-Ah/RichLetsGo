param($Folder, $Python)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../ops/windows/roles.ps1"
. "$PSScriptRoot/../ops/windows/management.ps1"
function Assert-Result($Value) { if (!$Value) { throw "Assertion failed at $($MyInvocation.ScriptLineNumber)" } }
function Assert-Rejected([scriptblock]$Call) {
    try { & $Call } catch { return }
    throw "Expected refusal at $($MyInvocation.ScriptLineNumber)"
}
foreach ($file in Get-ChildItem "$PSScriptRoot/../ops/windows/*.ps1") {
    $errors = $null
    $null = [Management.Automation.Language.Parser]::ParseFile($file.FullName,[ref]$null,[ref]$errors)
    Assert-Result (!$errors)
}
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
function Assert-ProtectedPath { if (!$protected) {throw 'untrusted'} }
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
$plan.Python = $Python; $protected = $false
Assert-Rejected { Invoke-Selection $plan Trader start }
Assert-Result ($global:calls.Count -eq 3)
$protected = $true
$plan.Python = $Python
Assert-Rejected { Invoke-Selection $plan Trader start }
Assert-Result ($global:calls.Count -eq 5 -and $global:calls[-1] -like '*start RichLetsGo-Trader*RunAs*')
$record = $null
$plan.Services.Dashboard = $null
Assert-Rejected { Invoke-Selection $plan Dashboard start }
Assert-Result ($global:calls.Count -eq 5)
