# aaagent one-shot installer for Windows. Safe to re-run.
#   .\install.ps1             install everything that is missing
#   .\install.ps1 -NoVscode   skip installing the VSCode extension
param([switch]$NoVscode)

$ErrorActionPreference = 'Stop'

$Root = $PSScriptRoot
$BinDir = Join-Path $env:USERPROFILE '.local\bin'
$OcAgents = Join-Path $env:USERPROFILE '.config\opencode\agents'
$ConfigDir = Join-Path $env:USERPROFILE '.config\aaagent'
$StepNo = 0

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

Step "opencode (workers)"
$OpenCode = Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -eq $OpenCode) {
  Warn "opencode not found. Install it with 'npm install -g @opencode/cli' (see https://opencode.ai/docs/) and run 'opencode auth login'."
} else {
  $AuthOk = $false
  try {
    $Auth = @(Invoke-Native { & opencode auth list 2>$null })
    if ($LASTEXITCODE -eq 0 -and (($Auth -join "`n") -match 'OpenCode Go')) { $AuthOk = $true }
  } catch {
    $AuthOk = $false
  }
  if ($AuthOk) {
    Ok "logged in to OpenCode Go"
  } else {
    Warn "not logged in to OpenCode Go; run 'opencode auth login'"
  }
}

Step "Claude Code CLI (orchestrator)"
# %USERPROFILE%\.local\bin first: the native installer puts claude.exe there without
# adding it to PATH, and later calls in this script look for claude in this PATH.
Prepend-ProcessPath $BinDir
$Claude = Get-Command claude -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -eq $Claude) {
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
} else {
  Ok "claude found"
}

Step "Antigravity CLI (optional)"
$Agy = Get-Command agy -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -eq $Agy) {
  Info "Antigravity CLI (agy) is optional and was not found. See https://antigravity.google/docs/cli/"
} else {
  Ok "agy found"
}

Step "worker agents for opencode"
New-Item -ItemType Directory -Force -Path $OcAgents | Out-Null
$AgentSource = Join-Path $Root 'opencode\agents'
Get-ChildItem -LiteralPath $AgentSource -Filter '*.md' -File -ErrorAction SilentlyContinue | ForEach-Object {
  $Dest = Join-Path $OcAgents $_.Name
  Copy-Item -LiteralPath $_.FullName -Destination $Dest -Force
  Ok "$($_.BaseName) copied to $OcAgents"
}
if ($null -ne $OpenCode) {
  try {
    Invoke-Native { & opencode reload 2>$null | Out-Null }
  } catch {
  }
}

Step "aaagent command"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$CmdFile = Join-Path $BinDir 'aaagent.cmd'
$AaagentScript = Join-Path $Root 'bin\aaagent'
# The launcher is exactly two lines with CRLF endings, the contract with the VSCode extension:
# @echo off & chcp 65001 >nul
# "<python.exe>" -X utf8 "<repo>\bin\aaagent" %*
# The first line switches cmd.exe to UTF-8 before it reads the second one, so non-ASCII paths work.
$Launcher = "@echo off & chcp 65001 >nul`r`n`"$Python`" -X utf8 `"$AaagentScript`" %*`r`n"
[IO.File]::WriteAllText($CmdFile, $Launcher, (New-Object System.Text.UTF8Encoding $false))
Ok "$CmdFile -> $AaagentScript"

$UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($null -eq $UserPath) { $UserPath = '' }
$NormBin = $BinDir.TrimEnd('\')
$OnPath = $false
foreach ($Entry in ($UserPath -split ';')) {
  if ($Entry.Trim().TrimEnd('\') -ieq $NormBin) { $OnPath = $true; break }
}
if (-not $OnPath) {
  if ($UserPath.Trim() -eq '') {
    $NewUserPath = $BinDir
  } else {
    $NewUserPath = $UserPath.TrimEnd(';') + ';' + $BinDir
  }
  [Environment]::SetEnvironmentVariable('Path', $NewUserPath, 'User')
  Ok "added $BinDir to the user PATH"
} else {
  Ok "$BinDir is already on the user PATH"
}

Step "configuration"
$ConfigFile = Join-Path $ConfigDir 'config.toml'
if (Test-Path -LiteralPath $ConfigFile -PathType Leaf) {
  Ok "kept existing $ConfigFile"
} else {
  New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
  $ConfigLines = @(
    '# aaagent user config. Only put overrides here; every option and its default',
    '# is listed in config.default.toml in the aaagent folder.',
    '#',
    '# [orchestrator]',
    '# model = "opus"',
    '#',
    '# [workers.worker1]',
    '# model = "opencode-go/deepseek-v4.1-flash"',
    '#',
    '# [workers.worker2]',
    '# model = "opencode-go/glm-5.3-flash"',
    '#',
    '# [flow]',
    '# default_worker = "worker1"',
    '# fallback_worker = "worker2"',
    '# max_review_rounds = 3',
    '# Workers are generic slots; add and remove them with `aaagent workers add|remove`.'
  )
  $ConfigText = ($ConfigLines -join "`n") + "`n"
  [IO.File]::WriteAllText($ConfigFile, $ConfigText, (New-Object System.Text.UTF8Encoding $false))
  Ok "created $ConfigFile"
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
    $BuildOk = $false
    try {
      $BuildOut = @(Invoke-Native { & $Python $BuildScript 2>$null })
      if ($LASTEXITCODE -eq 0) { $BuildOk = $true }
    } catch {
      $BuildOut = @()
    }
    if (-not $BuildOk -or $BuildOut.Count -eq 0) {
      Warn "could not build the VSCode extension; install it by hand: Extensions view, ... , Install from VSIX"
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
