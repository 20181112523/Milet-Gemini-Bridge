[CmdletBinding()]
param([string[]]$ChromeId = @(), [switch]$Web, [switch]$Desktop, [switch]$Shortcut, [string]$PythonExe = '')
$ErrorActionPreference = 'Stop'
function Run([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE" }
}
function Test-PythonVersionRange([string]$ExePath, [bool]$RequireUnder314 = $false) {
    if ([string]::IsNullOrWhiteSpace($ExePath) -or !(Test-Path $ExePath)) { return $false }
    if ($ExePath -match '\\WindowsApps\\python(\d+(\.\d+)?)?\.exe$') { return $false }
    $expr = if ($RequireUnder314) {
        'import sys; sys.exit(0 if (3, 11) <= sys.version_info < (3, 14) else 1)'
    } else {
        'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'
    }
    try {
        & $ExePath -c $expr 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}
function Select-PythonCommand([string]$Preferred) {
    if ($Preferred) { return @{ Exe = $Preferred; Args = @() } }
    $candidates = New-Object System.Collections.Generic.List[string]
    if (Get-Command py -ErrorAction SilentlyContinue) {
        # 校验 py --list-paths 中解释器路径真实存在，跳过已卸载残留条目
        $lines = & py --list-paths 2>$null
        foreach ($line in $lines) {
            if ($line -match '^\s*-V:([^\s]+)\s+\*?\s*(.+?\.exe)\s*$') {
                $exe = $Matches[2].Trim()
                if ((Test-Path $exe) -and ($exe -notin $candidates)) {
                    [void]$candidates.Add($exe)
                }
            }
        }
    }
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd -and $pyCmd.Source -and ($pyCmd.Source -notin $candidates)) {
        [void]$candidates.Add($pyCmd.Source)
    }
    foreach ($exe in $candidates) {
        if (Test-PythonVersionRange $exe $true) { return @{ Exe = $exe; Args = @() } }
    }
    foreach ($exe in $candidates) {
        if (Test-PythonVersionRange $exe $false) { return @{ Exe = $exe; Args = @() } }
    }
    if (Get-Command py -ErrorAction SilentlyContinue) { return @{ Exe = 'py'; Args = @('-3') } }
    return @{ Exe = 'python'; Args = @() }
}
function Get-DefaultChromeExtensionId([string]$RepoRoot) {
    $fallback = 'emacdnjklablpggjeffmmnmjpfdjieal'
    $manifestPath = Join-Path $RepoRoot 'extension\manifest.chromium.json'
    if (!(Test-Path $manifestPath)) { return $fallback }
    try {
        $json = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ([string]::IsNullOrWhiteSpace([string]$json.key)) { return $fallback }
        $der = [Convert]::FromBase64String([string]$json.key)
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try { $hash = $sha.ComputeHash($der) } finally { $sha.Dispose() }
        $sb = New-Object System.Text.StringBuilder 32
        for ($i = 0; $i -lt 16; $i++) {
            $b = $hash[$i]
            [void]$sb.Append([char]([int][char]'a' + (($b -shr 4) -band 0x0F)))
            [void]$sb.Append([char]([int][char]'a' + ($b -band 0x0F)))
        }
        return $sb.ToString()
    } catch {
        return $fallback
    }
}
$repo = Split-Path $PSScriptRoot
$install = if ($env:GEMINI_BRIDGE_INSTALL_DIR) { $env:GEMINI_BRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'GeminiBridge\install' }
$venv = Join-Path $install 'venv'
$bin = Join-Path $venv 'Scripts'
$python = Join-Path $bin 'python.exe'
if (!(Test-Path $python)) {
    $pySpec = Select-PythonCommand $PythonExe
    Run $pySpec.Exe ($pySpec.Args + @('-m', 'venv', $venv))
}
$backendSpec = if ($Desktop) { (Join-Path $repo 'backend') + '[desktop]' } else { Join-Path $repo 'backend' }
$packages = @($backendSpec)
if ($Web) { $packages += Join-Path $repo 'plugins\web' }
Run $python (@('-m','pip','install') + $packages)
if ($Desktop) {
    # 将独立桌面伴侣所需的只读前端静态资源与内置 Skill 同步进安装后的包目录
    $pkgRoot = (& $python -c "import gemini_bridge, pathlib; print(pathlib.Path(gemini_bridge.__file__).parent)").Trim()
    $uiDest = Join-Path $pkgRoot 'ui_assets'
    New-Item -ItemType Directory -Force (Join-Path $uiDest 'icons') | Out-Null
    New-Item -ItemType Directory -Force (Join-Path $uiDest 'locales') | Out-Null
    foreach ($rel in @('desktop_drawer.js', 'bridge_overlay.js', 'turn_progress.js', 'consent_detector.js', 'island_motion.js', 'api.js','client.js','i18n.js','index.html','panel.js','renderers.js','style.css','locales\en.js','locales\zh-CN.js','icons\icon.svg','icons\icon.ico','icons\icon-16.png','icons\icon-32.png','icons\icon-48.png','icons\icon-128.png','icons\icon-256.png')) {
        $src = Join-Path (Join-Path $repo 'extension\src') $rel
        if (Test-Path $src) {
            Copy-Item $src (Join-Path $uiDest $rel) -Force
        }
    }
    $skillSrc = Join-Path $repo 'skills\gemini-bridge-local-code'
    if (Test-Path $skillSrc) {
        $skillDest = Join-Path $pkgRoot 'skills\gemini-bridge-local-code'
        New-Item -ItemType Directory -Force $skillDest | Out-Null
        Copy-Item (Join-Path $skillSrc '*') $skillDest -Recurse -Force
    }
}
if ($Web -and !$env:GEMINI_BRIDGE_WEB_BROWSER_BIN) { Run $python @('-m','playwright','install','chromium','--only-shell') }
$bridge = Join-Path $bin 'gemini-bridge.exe'
Run $bridge @('init')
$arguments = @('install-host')
$allChromeIds = New-Object System.Collections.Generic.List[string]
$defaultChromeId = Get-DefaultChromeExtensionId $repo
if ($defaultChromeId) { [void]$allChromeIds.Add($defaultChromeId) }
foreach ($id in ($ChromeId -split ',' | Where-Object { $_ })) {
    $trimmed = $id.Trim()
    if ($trimmed -and ($trimmed -notin $allChromeIds)) { [void]$allChromeIds.Add($trimmed) }
}
foreach ($id in $allChromeIds) { $arguments += @('--chrome-id', $id) }
Run $bridge $arguments
$cliDir = Join-Path $install 'bin'
New-Item -ItemType Directory -Force $cliDir | Out-Null
$cliBridgeExe = Join-Path $cliDir 'gemini-bridge.exe'
$cliBridgeCmd = Join-Path $cliDir 'gemini-bridge.cmd'
$exposedCli = $cliBridgeExe
Copy-Item -LiteralPath $bridge -Destination $cliBridgeExe -Force
$exeSelfCheckOk = $false
try {
    & $cliBridgeExe --version *> $null
    if ($LASTEXITCODE -eq 0) { $exeSelfCheckOk = $true }
} catch {
    $exeSelfCheckOk = $false
}
if ($exeSelfCheckOk) {
    if (Test-Path -LiteralPath $cliBridgeCmd) {
        Remove-Item -LiteralPath $cliBridgeCmd -Force -ErrorAction SilentlyContinue
    }
} else {
    Remove-Item -LiteralPath $cliBridgeExe -Force -ErrorAction SilentlyContinue
    $pyEsc = $python.Replace('%', '%%')
    $cmdBody = "@echo off`r`n`"$pyEsc`" -m gemini_bridge.cli %*`r`n"
    [System.IO.File]::WriteAllBytes($cliBridgeCmd, [System.Text.Encoding]::ASCII.GetBytes($cmdBody))
    $exposedCli = $cliBridgeCmd
}
$userPath = [Environment]::GetEnvironmentVariable('Path','User')
if ($cliDir -notin ($userPath -split ';')) {
    [Environment]::SetEnvironmentVariable('Path', (($userPath, $cliDir | Where-Object { $_ }) -join ';'), 'User')
}
if ($Desktop -and $Shortcut) {
    $desktopPath = [Environment]::GetFolderPath('Desktop')
    $lnkPath = Join-Path $desktopPath 'Gemini Bridge.lnk'
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = Join-Path $bin 'pythonw.exe'
    $sc.Arguments = '-m gemini_bridge.cli app'
    $sc.WorkingDirectory = $env:USERPROFILE
    $icoPath = Join-Path $uiDest 'icons\icon.ico'
    if (Test-Path $icoPath) {
        $sc.IconLocation = "$icoPath,0"
    }
    $sc.Description = 'Gemini Bridge 独立桌面审批伴侣（配合官方 Gemini 桌面客户端）'
    $sc.Save()
    Write-Output "Created desktop shortcut: $lnkPath"
}
Write-Output "Installed $exposedCli. Open a new terminal to use gemini-bridge."
if ($Desktop) {
    Write-Output 'Run "gemini-bridge app" to launch MCP service + HTTPS tunnel + desktop approval companion together.'
}
if (!(Get-Command cloudflared -ErrorAction SilentlyContinue)) {
    Write-Output 'For a free HTTPS tunnel, install cloudflared with winget install Cloudflare.cloudflared.'
}
