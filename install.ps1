# aaagent one-shot installer for Windows. Safe to re-run.
#   .\install.ps1                              choose assistants and install what is missing
#   .\install.ps1 -Assistants google,opencode   choose without the checkbox prompt
#   .\install.ps1 -SkipLogin                   do not offer interactive logins
#   .\install.ps1 -NoVscode                    skip installing the VSCode extension
param(
  [switch]$NoVscode,
  [string[]]$Assistants = @(),
  [switch]$SkipLogin
)

$ErrorActionPreference = 'Stop'

$Root = $PSScriptRoot
$BinDir = Join-Path $env:USERPROFILE '.local\bin'
$OcAgents = Join-Path $env:USERPROFILE '.config\opencode\agents'
$ConfigDir = Join-Path $env:USERPROFILE '.config\aaagent'
$StepNo = 0
$GivenAssistants = $PSBoundParameters.ContainsKey('Assistants')
$AssistantsArg = ($Assistants -join ',')
$Interactive = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected

function Bold($Text) { Write-Host $Text -ForegroundColor White }
function Ok($Text) { Write-Host "  ok   $Text" -ForegroundColor Green }
function Warn($Text) { Write-Host "  warn $Text" -ForegroundColor Yellow }
function Info($Text) { Write-Host "  info $Text" }
function Fail($Text) {
  Write-Host "  FAIL $Text" -ForegroundColor Red
  exit 1
}
function Step($Text) {
  $script:StepNo = $script:StepNo + 1
  Bold "$($script:StepNo)/9 $Text"
}

# In Windows PowerShell 5.1, redirecting stderr of a native command throws under
# ErrorActionPreference Stop. Run native commands with Continue in a child scope.
function Invoke-Native([scriptblock]$Block) {
  $ErrorActionPreference = 'Continue'
  $global:LASTEXITCODE = -1
  & $Block
}

function Prepend-ProcessPath($Dir) {
  $Norm = $Dir.TrimEnd('\')
  $Parts = @($env:Path -split ';' | Where-Object { $_ -ne '' -and $_.TrimEnd('\') -ine $Norm })
  $env:Path = (@($Dir) + $Parts) -join ';'
}

function Invoke-Installer([string[]]$InstallerArgs) {
  $OldPythonPath = $env:PYTHONPATH
  try {
    $env:PYTHONPATH = Join-Path $Root 'lib'
    Invoke-Native { & $Python -X utf8 -m aaagent.installer @InstallerArgs }
  } finally {
    $env:PYTHONPATH = $OldPythonPath
  }
}

function Get-InstalledAssistants {
  $Found = @()
  if ($null -ne (Get-Command claude -ErrorAction SilentlyContinue | Select-Object -First 1)) { $Found += 'claude' }
  if ($null -ne (Get-Command agy -ErrorAction SilentlyContinue | Select-Object -First 1)) { $Found += 'google' }
  if ($null -ne (Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1)) { $Found += 'opencode' }
  return $Found
}

function Confirm-Login($Label) {
  if (-not $Interactive -or $SkipLogin) { return $false }
  $Answer = (Read-Host "  Log in to $Label now? [Y/n]").Trim().ToLowerInvariant()
  if ($Answer -eq '' -or $Answer -eq 'y' -or $Answer -eq 'yes') { return $true }
  return $false
}

function Add-ToUserPath($Dir) {
  $UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  if ($null -eq $UserPath) { $UserPath = '' }
  $Norm = $Dir.TrimEnd('\')
  $OnPath = $false
  foreach ($Entry in ($UserPath -split ';')) {
    if ($Entry.Trim().TrimEnd('\') -ieq $Norm) { $OnPath = $true; break }
  }
  if (-not $OnPath) {
    if ($UserPath.Trim() -eq '') {
      $NewUserPath = $Dir
    } else {
      $NewUserPath = $UserPath.TrimEnd(';') + ';' + $Dir
    }
    [Environment]::SetEnvironmentVariable('Path', $NewUserPath, 'User')
    Ok "added $Dir to the user PATH"
  } else {
    Ok "$Dir is already on the user PATH"
  }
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

function Find-Python {
  # Try python, python3 and py -3. A Microsoft Store stub prints nothing or fails.
  $Candidates = @(
    @{ Name = 'python'; Prefix = @() },
    @{ Name = 'python3'; Prefix = @() },
    @{ Name = 'py'; Prefix = @('-3') }
  )
  foreach ($Cand in $Candidates) {
    $Cmd = Get-Command $Cand.Name -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $Cmd) { continue }
    $Probe = @('-c', 'import sys; print(sys.executable); print(sys.version_info[0]); print(sys.version_info[1]); sys.exit(0 if sys.version_info >= (3, 11) else 1)')
    $PyArgs = @($Cand.Prefix) + $Probe
    $Out = @()
    try {
      $Out = @(Invoke-Native { & $Cand.Name @PyArgs 2>$null })
    } catch {
      continue
    }
    if ($LASTEXITCODE -ne 0) { continue }
    $Lines = @($Out | ForEach-Object { "$_".Trim() } | Where-Object { $_ -ne '' })
    if ($Lines.Count -lt 3) { continue }
    $Exe = $Lines[0]
    if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) { continue }
    $Major = 0
    $Minor = 0
    [void][int]::TryParse($Lines[1], [ref]$Major)
    [void][int]::TryParse($Lines[2], [ref]$Minor)
    if ($Major -lt 3 -or ($Major -eq 3 -and $Minor -lt 11)) { continue }
    return (Get-Item -LiteralPath $Exe).FullName
  }
  return $null
}

Step "prerequisites"
$Python = Find-Python
if ($null -eq $Python) {
  Fail "Python 3.11+ is required. Install it from https://www.python.org/downloads/ and run install.ps1 again."
}
Ok "python $Python"
$Git = Get-Command git -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -eq $Git) {
  Fail "git is required. Install it from https://git-scm.com/download/win and run install.ps1 again."
}
Ok "git found"

Step "choose coding assistants"
# Google's Windows installer puts agy.exe in %LOCALAPPDATA%\agy\bin; the native
# Claude installer puts claude.exe in $BinDir, and npm puts opencode.cmd in
# %APPDATA%\npm. Add all three before detecting anything.
if ($env:LOCALAPPDATA) { Prepend-ProcessPath (Join-Path $env:LOCALAPPDATA 'agy\bin') }
Prepend-ProcessPath $BinDir
if ($env:APPDATA) {
  $NpmDir = Join-Path $env:APPDATA 'npm'
  if (Test-Path -LiteralPath $NpmDir -PathType Container) { Prepend-ProcessPath $NpmDir }
}
$Installed = @(Get-InstalledAssistants)
$InstalledList = ($Installed -join ',')
if ($GivenAssistants -and $AssistantsArg.Trim() -eq '') {
  Fail "-Assistants was given with an empty list; choose from claude, google, opencode (or all, none)."
}
$SelectArgs = @('select', "--installed=$InstalledList")
if ($GivenAssistants) { $SelectArgs += "--assistants=$AssistantsArg" }
$SelectedLines = @()
try {
  $SelectedLines = @(Invoke-Installer -InstallerArgs $SelectArgs | ForEach-Object { "$_".Trim() } | Where-Object { $_ -ne '' })
  $SelectCode = $LASTEXITCODE
} catch {
  $SelectCode = 1
}
if ($SelectCode -eq 130) {
  Warn "cancelled; nothing was installed"
  exit 130
}
if ($SelectCode -ne 0) {
  Fail "could not select assistants; run install.ps1 again"
}
$Selected = @(($SelectedLines -join ',') -split ',' | Where-Object { $_ -ne '' })
if ($Selected.Count -eq 0) {
  Info "no assistants selected"
} else {
  Ok "selected $($Selected -join ',')"
}

Step "install the selected assistants"
if ($Selected.Count -eq 0) {
  Ok "nothing to install"
}
if ($Selected -contains 'claude' -and $null -eq (Get-Command claude -ErrorAction SilentlyContinue | Select-Object -First 1)) {
  Write-Host "  installing Claude Code (native installer)..."
  try {
    Invoke-Native { & powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://claude.ai/install.ps1 | iex' }
  } catch {
  }
  $Claude = Get-Command claude -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -ne $Claude) {
    Ok "installed Claude Code"
  } else {
    Warn "Claude Code install failed; aaagent will fall back to the VSCode extension's bundled claude if present"
  }
} elseif ($Selected -contains 'claude') {
  Ok "claude found"
}
if ($Selected -contains 'google' -and $null -eq (Get-Command agy -ErrorAction SilentlyContinue | Select-Object -First 1)) {
  Write-Host "  installing Antigravity CLI (native installer)..."
  try {
    Invoke-Native { & powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://antigravity.google/cli/install.ps1 | iex' }
  } catch {
  }
  $Agy = Get-Command agy -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -ne $Agy) {
    Ok "installed Antigravity CLI (agy)"
  } else {
    Warn "Antigravity CLI install failed; see https://antigravity.google/docs/cli/"
  }
} elseif ($Selected -contains 'google') {
  Ok "agy found"
}
if ($Selected -contains 'opencode' -and $null -eq (Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1)) {
  if ($env:APPDATA) {
    $NpmDir = Join-Path $env:APPDATA 'npm'
    if (Test-Path -LiteralPath $NpmDir -PathType Container) { Prepend-ProcessPath $NpmDir }
  }
  $Npm = Get-Command npm.cmd -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -eq $Npm) { $Npm = Get-Command npm -ErrorAction SilentlyContinue | Select-Object -First 1 }
  $NpmOk = $false
  if ($null -ne $Npm -and $Npm.Source) {
    try {
      Invoke-Native { & $Npm install -g '@opencode/cli' }
      if ($LASTEXITCODE -eq 0) { $NpmOk = $true }
    } catch {
      $NpmOk = $false
    }
  }
  # A fresh npm setup creates %APPDATA%\npm during the install, so check again.
  if ($env:APPDATA) {
    $NpmDir = Join-Path $env:APPDATA 'npm'
    if (Test-Path -LiteralPath $NpmDir -PathType Container) { Prepend-ProcessPath $NpmDir }
  }
  $OpenCode = Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -ne $OpenCode -and $env:APPDATA) {
    $NpmDir = Join-Path $env:APPDATA 'npm'
    if ($OpenCode.Source -and $OpenCode.Source.StartsWith($NpmDir, [StringComparison]::OrdinalIgnoreCase)) {
      Add-ToUserPath $NpmDir
    }
  }
  if ($null -ne $OpenCode) {
    Ok "installed OpenCode"
  } elseif ($NpmOk) {
    Warn "npm installed OpenCode but 'opencode' is not on PATH yet; open a new terminal and run 'opencode auth login'"
  } else {
    Info "npm was not usable for installing OpenCode"
    Warn "OpenCode install failed; run 'npm install -g @opencode/cli' (see https://opencode.ai/docs/)"
  }
} elseif ($Selected -contains 'opencode') {
  Ok "opencode found"
}

Step "log in to the selected assistants"
if ($Selected -contains 'claude' -and $null -ne (Get-Command claude -ErrorAction SilentlyContinue | Select-Object -First 1)) {
  $ClaudeAuthOk = $false
  try {
    $AuthOut = @(Invoke-Native { & claude auth status 2>$null })
    if (($AuthOut -join "`n") -match '"loggedIn"\s*:\s*true') { $ClaudeAuthOk = $true }
  } catch {
  }
  if ($ClaudeAuthOk) {
    Ok "logged in to Claude"
  } elseif (Confirm-Login 'Claude') {
    Write-Host "  logging in to Claude..."
    try {
      Invoke-Native { & claude auth login }
    } catch {
    }
    if ($LASTEXITCODE -eq 0) { Ok "Claude login finished" }
    else { Warn "Claude login failed; run 'claude auth login' later" }
  } else {
    Warn "not logged in to Claude; run 'claude auth login'"
  }
} elseif ($Selected -contains 'claude') {
  Warn "claude not found; install it, then run 'claude auth login'"
}
if ($Selected -contains 'google' -and $null -ne (Get-Command agy -ErrorAction SilentlyContinue | Select-Object -First 1)) {
  $AgyAuthOk = $false
  try {
    Invoke-Native { & agy login --status 2>$null | Out-Null }
    if ($LASTEXITCODE -eq 0) { $AgyAuthOk = $true }
  } catch {
  }
  if ($AgyAuthOk) {
    Ok "logged in to Antigravity CLI (agy)"
  } elseif (Confirm-Login 'Google') {
    Write-Host "  logging in to Antigravity CLI (agy)..."
    try {
      Invoke-Native { & agy login }
    } catch {
    }
    if ($LASTEXITCODE -eq 0) { Ok "Antigravity CLI login finished" }
    else { Warn "Antigravity CLI login failed; run 'agy login' later" }
  } else {
    Warn "not logged in to Antigravity CLI; run 'agy login'"
  }
} elseif ($Selected -contains 'google') {
  Warn "agy not found; install it, then run 'agy login'"
}
if ($Selected -contains 'opencode' -and $null -ne (Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1)) {
  $OcAuthOk = $false
  try {
    $AuthOut = @(Invoke-Native { & opencode auth list 2>$null })
    if ($LASTEXITCODE -eq 0 -and (($AuthOut -join "`n") -match 'OpenCode Go')) { $OcAuthOk = $true }
  } catch {
  }
  if ($OcAuthOk) {
    Ok "logged in to OpenCode Go"
  } elseif (Confirm-Login 'Opencode') {
    Write-Host "  logging in to OpenCode Go..."
    try {
      Invoke-Native { & opencode auth login }
    } catch {
    }
    if ($LASTEXITCODE -eq 0) { Ok "OpenCode login finished" }
    else { Warn "OpenCode login failed; run 'opencode auth login' later" }
  } else {
    Warn "not logged in to OpenCode Go; run 'opencode auth login'"
  }
} elseif ($Selected -contains 'opencode') {
  Warn "opencode not found; install it, then run 'opencode auth login'"
}

Step "worker agents for opencode"
if ($Selected -notcontains 'opencode' -and $null -eq (Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1)) {
  Ok "skipped (opencode is not selected)"
} else {
  New-Item -ItemType Directory -Force -Path $OcAgents | Out-Null
  $AgentSource = Join-Path $Root 'opencode\agents'
  Get-ChildItem -LiteralPath $AgentSource -Filter '*.md' -File -ErrorAction SilentlyContinue | ForEach-Object {
    $Dest = Join-Path $OcAgents $_.Name
    Copy-Item -LiteralPath $_.FullName -Destination $Dest -Force
    Ok "$($_.BaseName) copied to $OcAgents"
  }
  $OpenCode = Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -ne $OpenCode) {
    try {
      Invoke-Native { & opencode reload 2>$null | Out-Null }
    } catch {
    }
  }
}

Step "aaagent command"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$CmdFile = Join-Path $BinDir 'aaagent.cmd'
$AaagentScript = Join-Path $Root 'bin\aaagent'
$Existing = Get-Command aaagent -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -ne $Existing -and $Existing.Source -and $Existing.Source -ine $CmdFile) {
  Warn "another 'aaagent' exists at $($Existing.Source); $BinDir\aaagent.cmd will be used only if $BinDir comes first in PATH"
}
# The launcher is exactly two lines with CRLF endings, the contract with the VSCode extension:
# @echo off & chcp 65001 >nul
# "<python.exe>" -X utf8 "<repo>\bin\aaagent" %*
# The first line switches cmd.exe to UTF-8 before it reads the second one, so non-ASCII paths work.
$Launcher = "@echo off & chcp 65001 >nul`r`n`"$Python`" -X utf8 `"$AaagentScript`" %*`r`n"
[IO.File]::WriteAllText($CmdFile, $Launcher, (New-Object System.Text.UTF8Encoding $false))
Ok "$CmdFile -> $AaagentScript"

Add-ToUserPath $BinDir
if ($env:LOCALAPPDATA) {
  $AgyDir = Join-Path $env:LOCALAPPDATA 'agy\bin'
  if (Test-Path -LiteralPath (Join-Path $AgyDir 'agy.exe') -PathType Leaf) {
    Add-ToUserPath $AgyDir
  }
}

Step "configuration"
$ConfigFile = Join-Path $ConfigDir 'config.toml'
$Installed = @(Get-InstalledAssistants)
$ConfigArgs = @(
  'init-config',
  "--config=$ConfigFile",
  "--selected=$($Selected -join ',')",
  "--installed=$($Installed -join ',')"
)
$ConfigOut = @()
$ConfigOk = $false
try {
  $ConfigOut = @(Invoke-Installer -InstallerArgs $ConfigArgs | ForEach-Object { "$_".Trim() } | Where-Object { $_ -ne '' })
  if ($LASTEXITCODE -eq 0 -and $ConfigOut.Count -gt 0) { $ConfigOk = $true }
} catch {
  $ConfigOk = $false
}
if ($ConfigOk) {
  Ok "$($ConfigOut[$ConfigOut.Count - 1])"
} else {
  Warn "could not create $ConfigFile with aaagent.installer; run 'aaagent model' later to choose models"
}

Step "VSCode extension"
if ($NoVscode) {
  Warn "skipped (-NoVscode)"
} else {
  $CodeCmd = Find-CodeCmd
  if ($null -eq $CodeCmd) {
    Warn "VSCode not found on this machine; skipped. Run install.ps1 again after installing VSCode."
  } else {
    $BuildScript = Join-Path $Root 'vscode\build_vsix.py'
    $BuildOut = @()
    $BuildStderrLines = @()
    $BuildOk = $false
    try {
      $BuildRaw = @(Invoke-Native { & $Python $BuildScript 2>&1 })
      $BuildCode = $LASTEXITCODE
      if ($BuildCode -eq 0) { $BuildOk = $true }
      # Merged stderr lines arrive as ErrorRecord objects; only strings are stdout.
      $BuildOut = @($BuildRaw | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] })
      $BuildStderrLines = @($BuildRaw | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] } | ForEach-Object { "$($_.Exception.Message)" } | Where-Object { "$_".Trim() -ne '' })
    } catch {
      $BuildOut = @()
      $BuildStderrLines = @("$($_.Exception.Message)" | Where-Object { "$_".Trim() -ne '' })
    }
    if (-not $BuildOk -or $BuildOut.Count -eq 0) {
      Warn "could not build the VSCode extension; install it by hand: Extensions view, ... , Install from VSIX"
      $BuildShow = @($BuildStderrLines | Where-Object { "$_".Trim() -ne '' })
      if ($BuildShow.Count -gt 5) { $BuildShow = @($BuildShow[($BuildShow.Count - 5)..($BuildShow.Count - 1)]) }
      foreach ($BuildLine in $BuildShow) { Info "$BuildLine" }
    } else {
      $Vsix = "$($BuildOut[$BuildOut.Count - 1])".Trim()
      if (-not (Test-Path -LiteralPath $Vsix -PathType Leaf)) {
        Warn "could not find the built extension at $Vsix"
      } else {
        Invoke-Native { & $CodeCmd --install-extension $Vsix --force 2>$null | Out-Null }
        if ($LASTEXITCODE -eq 0) {
          Ok "installed $(Split-Path -Leaf $Vsix). In VSCode run 'Developer: Reload Window' to load it."
        } else {
          Warn "could not install $Vsix with $CodeCmd; install it by hand: Extensions view, ... , Install from VSIX"
        }
      }
    }
  }
}

Step "checking the installation"
try {
  Invoke-Native { & $CmdFile doctor }
} catch {
}
Write-Host
Bold "done. Open a new terminal, cd into a project and run: aaagent"
