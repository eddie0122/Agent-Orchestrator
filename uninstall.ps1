# Remove what install.ps1 copied. Keeps opencode, Claude Code, your config
# (%USERPROFILE%\.config\aaagent), the user PATH entry and your logins.
$ErrorActionPreference = 'Stop'

$Root = $PSScriptRoot
$BinDir = Join-Path $env:USERPROFILE '.local\bin'
$CmdFile = Join-Path $BinDir 'aaagent.cmd'

# In Windows PowerShell 5.1, redirecting stderr of a native command throws under
# ErrorActionPreference Stop. Run native commands with Continue in a child scope.
function Invoke-Native([scriptblock]$Block) {
  $ErrorActionPreference = 'Continue'
  $global:LASTEXITCODE = -1
  & $Block
}

function Find-CodeCmd {
  $Cmd = Get-Command code -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -ne $Cmd -and $Cmd.Source) {
    if ($Cmd.Source -like '*.cmd' -and (Test-Path -LiteralPath $Cmd.Source -PathType Leaf)) {
      return $Cmd.Source
    }
    $Nearby = Join-Path (Split-Path -Parent $Cmd.Source) 'code.cmd'
    if (Test-Path -LiteralPath $Nearby -PathType Leaf) { return $Nearby }
  }
  $Candidates = @()
  if ($env:LOCALAPPDATA) {
    $Candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Microsoft VS Code\bin\code.cmd')
  }
  if ($env:ProgramFiles) {
    $Candidates += (Join-Path $env:ProgramFiles 'Microsoft VS Code\bin\code.cmd')
  }
  # The VSCode installer records a custom install folder in its uninstall key.
  $UninstallRoots = @(
    'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall',
    'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall',
    'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall'
  )
  foreach ($UninstallRoot in $UninstallRoots) {
    foreach ($Key in @(Get-ChildItem -LiteralPath $UninstallRoot -ErrorAction SilentlyContinue)) {
      if ("$($Key.GetValue('DisplayName'))" -notlike 'Microsoft Visual Studio Code*') { continue }
      $Location = "$($Key.GetValue('InstallLocation'))".Trim().Trim('"')
      if ($Location -ne '') { $Candidates += (Join-Path $Location 'bin\code.cmd') }
    }
  }
  foreach ($Candidate in $Candidates) {
    if (Test-Path -LiteralPath $Candidate -PathType Leaf) { return $Candidate }
  }
  return $null
}

# Remove the launcher only if it points at this aaagent folder.
if (Test-Path -LiteralPath $CmdFile -PathType Leaf) {
  $Marker = Join-Path $Root 'bin\aaagent'
  $Text = [IO.File]::ReadAllText($CmdFile)
  if ($Text.IndexOf($Marker, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
    Remove-Item -LiteralPath $CmdFile -Force
    Write-Host "removed $CmdFile"
  } else {
    Write-Host "kept $CmdFile (it points at another aaagent folder)"
  }
}

# Remove a copied agent file only when its content equals the repository's copy.
$AgentSource = Join-Path $Root 'opencode\agents'
$OcAgents = Join-Path $env:USERPROFILE '.config\opencode\agents'
if (Test-Path -LiteralPath $AgentSource -PathType Container) {
  Get-ChildItem -LiteralPath $AgentSource -Filter '*.md' -File -ErrorAction SilentlyContinue | ForEach-Object {
    $Target = Join-Path $OcAgents $_.Name
    if (Test-Path -LiteralPath $Target -PathType Leaf) {
      $SourceBytes = [IO.File]::ReadAllBytes($_.FullName)
      $TargetBytes = [IO.File]::ReadAllBytes($Target)
      $SourceText = [Convert]::ToBase64String($SourceBytes)
      $TargetText = [Convert]::ToBase64String($TargetBytes)
      if ($SourceText -ceq $TargetText) {
        Remove-Item -LiteralPath $Target -Force
        Write-Host "removed $Target"
      }
    }
  }
}

$OpenCode = Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -ne $OpenCode) {
  try {
    Invoke-Native { & opencode reload 2>$null | Out-Null }
  } catch {
  }
}

# Uninstall the VSCode extension from the local VSCode CLI when present.
$CodeCmd = Find-CodeCmd
if ($null -ne $CodeCmd) {
  $Extensions = @()
  try {
    $Extensions = @(Invoke-Native { & $CodeCmd --list-extensions 2>$null })
  } catch {
    $Extensions = @()
  }
  $Installed = $false
  foreach ($Extension in $Extensions) {
    if ("$Extension".Trim() -ieq 'local.aaagent') { $Installed = $true; break }
  }
  if ($Installed) {
    Invoke-Native { & $CodeCmd --uninstall-extension local.aaagent 2>$null | Out-Null }
    if ($LASTEXITCODE -eq 0) {
      Write-Host "removed VSCode extension local.aaagent"
    } else {
      Write-Host "could not remove VSCode extension local.aaagent"
    }
  }
}

Write-Host "aaagent uninstalled. Config (%USERPROFILE%\.config\aaagent), the user PATH entry and your logins were left in place."
