# Lets other PCs on the office network reach the app on this PC.
#
#   lan_access.ps1 -Port 2020 -Check   -> exit 0 when other PCs can get in, 1 when Windows Firewall blocks them
#   lan_access.ps1 -Port 2020 -Fix     -> (run as administrator) opens the port and turns off the
#                                          inbound "Block" rules Windows made for python.exe
#
# Why: Windows Firewall drops connections from other PCs before they reach the app.
#  - Adding a firewall rule needs administrator rights; start_app.bat used to try it quietly and
#    it failed without a word when the window was not "Run as administrator".
#  - When someone pressed Cancel on the "Allow Python to communicate" pop-up, Windows created
#    inbound BLOCK rules for python.exe. A block rule wins over any allow rule.
param(
  [int]$Port = 2020,
  [switch]$Check,
  [switch]$Fix
)
$ErrorActionPreference = "SilentlyContinue"
$ruleName = "karnex-ai-hr-$Port"

function Get-PythonBlockRules {
  $rules = Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True
  $out = @()
  foreach ($r in $rules) {
    $prog = ($r | Get-NetFirewallApplicationFilter).Program
    if ($prog -and $prog -match 'python') { $out += $r }
  }
  return $out
}

function Test-PortRule {
  $r = Get-NetFirewallRule -DisplayName $ruleName | Where-Object { $_.Enabled -eq 'True' -and $_.Action -eq 'Allow' -and $_.Direction -eq 'Inbound' }
  if (-not $r) { return $false }
  foreach ($one in $r) {
    $pf = $one | Get-NetFirewallPortFilter
    $profile = [string]$one.Profile
    if ($pf.LocalPort -contains "$Port" -and ($profile -eq 'Any' -or ($profile -match 'Public' -and $profile -match 'Private'))) { return $true }
  }
  return $false
}

function Test-FirewallOff {
  $on = Get-NetFirewallProfile | Where-Object { $_.Enabled -eq 'True' }
  return -not $on
}

if ($Fix) {
  Write-Host "Opening port $Port for other PCs on the network..."
  Get-NetFirewallRule -DisplayName $ruleName | Remove-NetFirewallRule
  New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -Profile Any | Out-Null
  $blocks = Get-PythonBlockRules
  foreach ($b in $blocks) {
    Write-Host ("Turning off Windows block rule: " + $b.DisplayName)
    $b | Disable-NetFirewallRule
  }
  if ((Test-PortRule) -and -not (Get-PythonBlockRules)) {
    Write-Host "Done - other PCs can now reach port $Port."
    Start-Sleep -Seconds 2
    exit 0
  }
  Write-Host "Could not change the firewall. Run this window as administrator."
  Start-Sleep -Seconds 5
  exit 1
}

# -Check (default)
if (Test-FirewallOff) { exit 0 }
$problems = @()
if (-not (Test-PortRule)) { $problems += "no firewall rule opens port $Port" }
$blocks = Get-PythonBlockRules
if ($blocks) { $problems += ("Windows has " + $blocks.Count + " inbound block rule(s) for python.exe") }
$cat = (Get-NetConnectionProfile | Select-Object -First 1).NetworkCategory
if ($problems.Count -eq 0) { exit 0 }
Write-Host ("Firewall: " + ($problems -join "; ") + ". Network type: " + $cat)
exit 1
