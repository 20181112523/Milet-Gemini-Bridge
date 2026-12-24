[CmdletBinding()]
param(
    [string]$Version = '',
    [string]$SourceDir = '',
    [string[]]$ChromeId = @(),
    [switch]$Web,
    [switch]$NoDesktop,
    [switch]$NoShortcut,
    [switch]$SkipCloudflared,
    [switch]$Launch,
    [string]$PythonExe = '',
    [string]$InstallDir = '',
    [string]$Repo = ''
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$DefaultChromeExtensionId = 'emacdnjklablpggjeffmmnmjpfdjieal'

function Test-TruthyEnv([string]$Name) {
    $val = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrWhiteSpace($val)) { return $false }
    return $val.Trim().ToLowerInvariant() -in @('1', 'true', 'yes', 'on')
}

function Write-Step([string]$Message) {
    Write-Host "[gemini-bridge] $Message" -ForegroundColor Cyan
}

function Write-WarnLine([string]$Message) {
    Write-Host "[gemini-bridge] WARN: $Message" -ForegroundColor Yellow
}

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program exited with code $LASTEXITCODE"
    }
}

function Get-HostArch {
    $arch = $env:PROCESSOR_ARCHITEW6432
    if ([string]::IsNullOrWhiteSpace($arch)) { $arch = $env:PROCESSOR_ARCHITECTURE }
    switch ($arch.ToUpperInvariant()) {
        'ARM64' { return 'arm64' }
        'AMD64' { return 'amd64' }
        default { return 'amd64' }
    }
}

function Get-LatestReleaseTag([string]$GitHubRepo) {
    $url = "https://github.com/$GitHubRepo/releases/latest"
    try {
        $req = [System.Net.HttpWebRequest]::Create($url)
        $req.Method = 'HEAD'
        $req.AllowAutoRedirect = $false
        $req.UserAgent = 'GeminiBridge-Bootstrap/1.0'
        $resp = $req.GetResponse()
        try {
            $loc = $resp.Headers['Location']
            if ($loc -and ($loc -match '/releases/tag/([^/?#]+)')) {
                return $Matches[1]
            }
        } finally {
            $resp.Close()
        }
    } catch [System.Net.WebException] {
        if ($_.Exception.Response) {
            $loc = $_.Exception.Response.Headers['Location']
            $_.Exception.Response.Close()
            if ($loc -and ($loc -match '/releases/tag/([^/?#]+)')) {
                return $Matches[1]
            }
        }
    }
    try {
        $api = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/$GitHubRepo/releases/latest" -Headers @{ 'User-Agent' = 'GeminiBridge-Bootstrap/1.0' }
        if ($api.tag_name) { return [string]$api.tag_name }
    } catch {
        Write-WarnLine "Could not resolve latest release tag; falling back to branch 'main'."
    }
    return 'main'
}

function Invoke-DownloadFile([string]$Uri, [string]$OutFile) {
    $parent = Split-Path -Parent $OutFile
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    Invoke-WebRequest -UseBasicParsing -Uri $Uri -OutFile $OutFile -Headers @{ 'User-Agent' = 'GeminiBridge-Bootstrap/1.0' }
}

function Expand-ZipClean([string]$ZipPath, [string]$DestDir) {
    if (Test-Path -LiteralPath $DestDir) {
        Remove-Item -LiteralPath $DestDir -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $DestDir | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $DestDir)
}

function Get-ChromeExtensionIdFromManifest([string]$ManifestPath) {
    if (!(Test-Path -LiteralPath $ManifestPath)) { return $null }
    try {
        $json = Get-Content -LiteralPath $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ([string]::IsNullOrWhiteSpace([string]$json.key)) { return $null }
        $der = [Convert]::FromBase64String([string]$json.key)
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            $hash = $sha.ComputeHash($der)
        } finally {
            $sha.Dispose()
        }
        $sb = New-Object System.Text.StringBuilder 32
        for ($i = 0; $i -lt 16; $i++) {
            $b = $hash[$i]
            [void]$sb.Append([char]([int][char]'a' + (($b -shr 4) -band 0x0F)))
            [void]$sb.Append([char]([int][char]'a' + ($b -band 0x0F)))
        }
        return $sb.ToString()
    } catch {
        return $null
    }
}

function Test-ValidPythonRange([string]$ExePath, [bool]$RequireUnder314 = $false) {
    if ([string]::IsNullOrWhiteSpace($ExePath)) { return $false }
    if (!(Test-Path -LiteralPath $ExePath)) { return $false }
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

function Find-LocalPython311([string]$Preferred) {
    if ($Preferred) {
        if (Test-ValidPythonRange $Preferred $false) { return $Preferred }
        throw "Specified PythonExe is not Python 3.11+: $Preferred"
    }
    $candidates = New-Object System.Collections.Generic.List[string]
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $lines = & py --list-paths 2>$null
        foreach ($line in $lines) {
            if ($line -match '^\s*-V:([^\s]+)\s+\*?\s*(.+?\.exe)\s*$') {
                $exe = $Matches[2].Trim()
                if ($exe -and ($exe -notin $candidates)) { [void]$candidates.Add($exe) }
            }
        }
    }
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd -and $pyCmd.Source -and ($pyCmd.Source -notin $candidates)) {
        [void]$candidates.Add($pyCmd.Source)
    }
    # Prefer Python 3.11-3.13 first so pywebview/pythonnet prebuilt wheels resolve cleanly on Windows.
    foreach ($exe in $candidates) {
        if (Test-ValidPythonRange $exe $true) { return $exe }
    }
    foreach ($exe in $candidates) {
        if (Test-ValidPythonRange $exe $false) { return $exe }
    }
    return $null
}

function Ensure-UvBinary([string]$CliDir, [string]$TempDir) {
    $existing = Get-Command uv -ErrorAction SilentlyContinue
    if ($existing) { return $existing.Source }
    $localUv = Join-Path $CliDir 'uv.exe'
    if (Test-Path -LiteralPath $localUv) { return $localUv }

    $arch = Get-HostArch
    $uvAsset = if ($arch -eq 'arm64') { 'uv-aarch64-pc-windows-msvc.zip' } else { 'uv-x86_64-pc-windows-msvc.zip' }
    $uvUrl = "https://github.com/astral-sh/uv/releases/latest/download/$uvAsset"
    $uvZip = Join-Path $TempDir $uvAsset
    $uvExtract = Join-Path $TempDir 'uv-extract'

    Write-Step "Downloading uv ($uvAsset) to manage Python automatically..."
    try {
        Invoke-DownloadFile $uvUrl $uvZip
        Expand-ZipClean $uvZip $uvExtract
        $foundUv = Get-ChildItem -Path $uvExtract -Filter 'uv.exe' -Recurse | Select-Object -First 1
        if ($foundUv) {
            New-Item -ItemType Directory -Force -Path $CliDir | Out-Null
            Copy-Item -LiteralPath $foundUv.FullName -Destination $localUv -Force
            return $localUv
        }
    } catch {
        Write-WarnLine "Failed to download uv ($($_.Exception.Message)); falling back to local Python."
    }
    return $null
}

function Ensure-CloudflaredBinary([string]$CliDir) {
    $existing = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Step "cloudflared already available: $($existing.Source)"
        return $existing.Source
    }
    $localCf = Join-Path $CliDir 'cloudflared.exe'
    if (Test-Path -LiteralPath $localCf) {
        Write-Step "cloudflared already installed: $localCf"
        return $localCf
    }
    $cfUrl = 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe'
    $tmpCf = "$localCf.tmp"
    Write-Step 'Downloading cloudflared for built-in HTTPS tunnels...'
    try {
        Invoke-DownloadFile $cfUrl $tmpCf
        Move-Item -LiteralPath $tmpCf -Destination $localCf -Force
        Write-Step "Installed cloudflared: $localCf"
        return $localCf
    } catch {
        if (Test-Path -LiteralPath $tmpCf) { Remove-Item -LiteralPath $tmpCf -Force -ErrorAction SilentlyContinue }
        Write-WarnLine "Could not download cloudflared automatically ($($_.Exception.Message)). You can install it later via: winget install Cloudflare.cloudflared"
        return $null
    }
}

function Copy-DesktopAssets([string]$RepoDir, [string]$VenvPython) {
    $pkgRoot = (& $VenvPython -c "import gemini_bridge, pathlib; print(pathlib.Path(gemini_bridge.__file__).parent)").Trim()
    $uiDest = Join-Path $pkgRoot 'ui_assets'
    New-Item -ItemType Directory -Force -Path (Join-Path $uiDest 'icons') | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $uiDest 'locales') | Out-Null
    $uiFiles = @(
        'desktop_drawer.js', 'bridge_overlay.js', 'turn_progress.js', 'consent_detector.js', 'island_motion.js', 'api.js', 'client.js', 'i18n.js', 'index.html', 'panel.js', 'renderers.js', 'style.css',
        'locales\en.js', 'locales\zh-CN.js',
        'icons\icon.svg', 'icons\icon.ico', 'icons\icon-16.png', 'icons\icon-32.png',
        'icons\icon-48.png', 'icons\icon-128.png', 'icons\icon-256.png'
    )
    $extSrc = Join-Path $RepoDir 'extension\src'
    foreach ($rel in $uiFiles) {
        $src = Join-Path $extSrc $rel
        if (Test-Path -LiteralPath $src) {
            Copy-Item -LiteralPath $src -Destination (Join-Path $uiDest $rel) -Force
        }
    }
    $skillSrc = Join-Path $RepoDir 'skills\gemini-bridge-local-code'
    if (Test-Path -LiteralPath $skillSrc) {
        $skillDest = Join-Path $pkgRoot 'skills\gemini-bridge-local-code'
        New-Item -ItemType Directory -Force -Path $skillDest | Out-Null
        Copy-Item -Path (Join-Path $skillSrc '*') -Destination $skillDest -Recurse -Force
    }
    return $uiDest
}

function Assemble-ChromiumExtensionFromSource([string]$RepoDir, [string]$DestDir) {
    $srcDir = Join-Path $RepoDir 'extension\src'
    $manifestSrc = Join-Path $RepoDir 'extension\manifest.chromium.json'
    if (!(Test-Path -LiteralPath $srcDir) -or !(Test-Path -LiteralPath $manifestSrc)) {
        return $false
    }
    if (Test-Path -LiteralPath $DestDir) { Remove-Item -LiteralPath $DestDir -Recurse -Force }
    New-Item -ItemType Directory -Force -Path (Join-Path $DestDir 'icons') | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $DestDir 'locales') | Out-Null
    $runtimeFiles = @(
        'island_motion.js', 'api.js', 'background.js', 'bridge_overlay.js', 'turn_progress.js', 'client.js', 'consent_detector.js',
        'content_boot.js', 'i18n.js', 'locales\en.js', 'locales\zh-CN.js', 'index.html',
        'panel.js', 'renderers.js', 'style.css',
        'icons\icon.svg', 'icons\icon-16.png', 'icons\icon-32.png', 'icons\icon-48.png', 'icons\icon-128.png'
    )
    foreach ($rel in $runtimeFiles) {
        $src = Join-Path $srcDir $rel
        if (Test-Path -LiteralPath $src) {
            Copy-Item -LiteralPath $src -Destination (Join-Path $DestDir $rel) -Force
        }
    }
    Copy-Item -LiteralPath $manifestSrc -Destination (Join-Path $DestDir 'manifest.json') -Force
    return $true
}

# Resolve effective options (parameters override env vars)
if ([string]::IsNullOrWhiteSpace($Repo)) {
    $Repo = if ($env:GEMINI_BRIDGE_REPO) { $env:GEMINI_BRIDGE_REPO } else { '20181112523/Milet-Gemini-Bridge' }
}
if ([string]::IsNullOrWhiteSpace($Version) -and $env:GEMINI_BRIDGE_VERSION) { $Version = $env:GEMINI_BRIDGE_VERSION }
if ([string]::IsNullOrWhiteSpace($SourceDir) -and $env:GEMINI_BRIDGE_SOURCE_DIR) { $SourceDir = $env:GEMINI_BRIDGE_SOURCE_DIR }
if ([string]::IsNullOrWhiteSpace($PythonExe) -and $env:GEMINI_BRIDGE_PYTHON) { $PythonExe = $env:GEMINI_BRIDGE_PYTHON }
if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    $InstallDir = if ($env:GEMINI_BRIDGE_INSTALL_DIR) { $env:GEMINI_BRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'GeminiBridge\install' }
}
if (!$Web -and (Test-TruthyEnv 'GEMINI_BRIDGE_WEB')) { $Web = $true }
if (!$NoDesktop -and (Test-TruthyEnv 'GEMINI_BRIDGE_NO_DESKTOP')) { $NoDesktop = $true }
if (!$NoShortcut -and (Test-TruthyEnv 'GEMINI_BRIDGE_NO_SHORTCUT')) { $NoShortcut = $true }
if (!$SkipCloudflared -and (Test-TruthyEnv 'GEMINI_BRIDGE_SKIP_CLOUDFLARED')) { $SkipCloudflared = $true }
if (!$Launch -and (Test-TruthyEnv 'GEMINI_BRIDGE_LAUNCH')) { $Launch = $true }
if ($env:GEMINI_BRIDGE_CHROME_ID) {
    $ChromeId += ($env:GEMINI_BRIDGE_CHROME_ID -split ',' | Where-Object { ![string]::IsNullOrWhiteSpace($_) })
}

$useDesktop = !$NoDesktop
$createShortcut = $useDesktop -and (!$NoShortcut)

$rootBase = Split-Path -Parent $InstallDir
if ([string]::IsNullOrWhiteSpace($rootBase)) { $rootBase = Join-Path $env:LOCALAPPDATA 'GeminiBridge' }
$extRoot = Join-Path $rootBase 'extension'
$chromiumExtDir = Join-Path $extRoot 'chromium'
$venvDir = Join-Path $InstallDir 'venv'
$venvBin = Join-Path $venvDir 'Scripts'
$venvPython = Join-Path $venvBin 'python.exe'
$cliDir = Join-Path $InstallDir 'bin'

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path $cliDir | Out-Null

$tempDir = Join-Path ([System.IO.Path]::GetTempPath()) ("gemini-bridge-bootstrap-" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $tempDir | Out-Null

try {
    # 1. Locate or download source repository
    $repoDir = $null
    $resolvedTag = $null
    if ($SourceDir) {
        $resolvedSrc = (Resolve-Path -LiteralPath $SourceDir).Path
        if (!(Test-Path -LiteralPath (Join-Path $resolvedSrc 'backend\pyproject.toml'))) {
            throw "Invalid SourceDir (backend\pyproject.toml not found): $resolvedSrc"
        }
        $repoDir = $resolvedSrc
        Write-Step "Using local source directory: $repoDir"
    } elseif ($PSScriptRoot -and (Test-Path -LiteralPath (Join-Path (Split-Path -Parent $PSScriptRoot) 'backend\pyproject.toml'))) {
        $repoDir = Split-Path -Parent $PSScriptRoot
        Write-Step "Detected local repository: $repoDir"
    } else {
        $resolvedTag = if ([string]::IsNullOrWhiteSpace($Version)) { Get-LatestReleaseTag $Repo } else { $Version.Trim() }
        $archiveUrl = if ($resolvedTag -eq 'main') {
            "https://github.com/$Repo/archive/refs/heads/main.zip"
        } else {
            "https://github.com/$Repo/archive/refs/tags/$resolvedTag.zip"
        }
        $srcZip = Join-Path $tempDir 'source.zip'
        $srcExtract = Join-Path $tempDir 'source'
        Write-Step "Downloading Gemini Bridge ($resolvedTag)..."
        Invoke-DownloadFile $archiveUrl $srcZip
        Expand-ZipClean $srcZip $srcExtract
        $topDir = Get-ChildItem -LiteralPath $srcExtract -Directory | Select-Object -First 1
        if (!$topDir -or !(Test-Path -LiteralPath (Join-Path $topDir.FullName 'backend\pyproject.toml'))) {
            throw 'Downloaded archive does not contain backend\pyproject.toml.'
        }
        $repoDir = $topDir.FullName
    }

    # 2. Prepare Chromium extension in a permanent directory
    $extReady = $false
    if ($resolvedTag -and ($resolvedTag -ne 'main')) {
        $extZipUrl = "https://github.com/$Repo/releases/download/$resolvedTag/gemini-bridge-chromium.zip"
        $extZip = Join-Path $tempDir 'gemini-bridge-chromium.zip'
        try {
            Write-Step "Downloading Chromium extension ($resolvedTag)..."
            Invoke-DownloadFile $extZipUrl $extZip
            Expand-ZipClean $extZip $chromiumExtDir
            $extReady = Test-Path -LiteralPath (Join-Path $chromiumExtDir 'manifest.json')
        } catch {
            Write-WarnLine "Release chromium zip unavailable ($($_.Exception.Message)); assembling from source..."
        }
    }
    if (!$extReady) {
        $distChromium = Join-Path $repoDir 'dist\chromium'
        if (Test-Path -LiteralPath (Join-Path $distChromium 'manifest.json')) {
            if (Test-Path -LiteralPath $chromiumExtDir) { Remove-Item -LiteralPath $chromiumExtDir -Recurse -Force }
            New-Item -ItemType Directory -Force -Path $chromiumExtDir | Out-Null
            Copy-Item -Path (Join-Path $distChromium '*') -Destination $chromiumExtDir -Recurse -Force
            $extReady = $true
        } else {
            $extReady = Assemble-ChromiumExtensionFromSource $repoDir $chromiumExtDir
        }
    }

    $manifestChromeId = if ($extReady) {
        Get-ChromeExtensionIdFromManifest (Join-Path $chromiumExtDir 'manifest.json')
    } else {
        $null
    }
    $hasFixedKey = ![string]::IsNullOrWhiteSpace($manifestChromeId)

    # 3. Create isolated Python 3.11-3.13 environment (auto-managed via uv if needed)
    $uvExe = if ([string]::IsNullOrWhiteSpace($PythonExe)) { Ensure-UvBinary $cliDir $tempDir } else { $null }
    if ($uvExe) {
        if (!(Test-Path -LiteralPath $venvPython)) {
            Write-Step 'Creating isolated Python environment (3.11-3.13) via uv...'
            Invoke-Checked $uvExe @('venv', '--python', '>=3.11,<3.14', $venvDir)
        }
    } else {
        if (!(Test-Path -LiteralPath $venvPython)) {
            $localPy = Find-LocalPython311 $PythonExe
            if (!$localPy) {
                throw 'Python 3.11+ was not found and uv could not be downloaded. Please install Python 3.11+ or check network connectivity.'
            }
            Write-Step "Creating Python virtual environment using $localPy..."
            Invoke-Checked $localPy @('-m', 'venv', $venvDir)
        }
    }

    # 4. Install backend (+ optional desktop & web plugin)
    $backendSpec = if ($useDesktop) { (Join-Path $repoDir 'backend') + '[desktop]' } else { Join-Path $repoDir 'backend' }
    $packages = @($backendSpec)
    if ($Web) { $packages += (Join-Path $repoDir 'plugins\web') }

    Write-Step 'Installing Gemini Bridge local service...'
    if ($uvExe) {
        Invoke-Checked $uvExe (@('pip', 'install', '--python', $venvPython) + $packages)
    } else {
        Invoke-Checked $venvPython (@('-m', 'pip', 'install') + $packages)
    }

    $uiDest = $null
    if ($useDesktop) {
        $uiDest = Copy-DesktopAssets $repoDir $venvPython
    }

    if ($Web -and !$env:GEMINI_BRIDGE_WEB_BROWSER_BIN) {
        Write-Step 'Installing headless Chromium shell for web plugin...'
        Invoke-Checked $venvPython @('-m', 'playwright', 'install', 'chromium', '--only-shell')
    }

    # 5. Initialize state & register Native Messaging hosts
    $bridgeExe = Join-Path $venvBin 'gemini-bridge.exe'
    Invoke-Checked $bridgeExe @('init')

    $allChromeIds = New-Object System.Collections.Generic.List[string]
    if ($hasFixedKey) {
        [void]$allChromeIds.Add($manifestChromeId)
    } else {
        [void]$allChromeIds.Add($DefaultChromeExtensionId)
    }
    foreach ($entry in $ChromeId) {
        foreach ($piece in ($entry -split ',')) {
            $trimmed = $piece.Trim()
            if ($trimmed -and ($trimmed -notin $allChromeIds)) {
                [void]$allChromeIds.Add($trimmed)
            }
        }
    }

    $hostArgs = @('install-host')
    foreach ($id in $allChromeIds) {
        $hostArgs += @('--chrome-id', $id)
    }
    Write-Step 'Registering browser Native Messaging hosts...'
    Invoke-Checked $bridgeExe $hostArgs

    # 6. Expose gemini-bridge on User PATH & install cloudflared
    $cliBridgeExe = Join-Path $cliDir 'gemini-bridge.exe'
    $cliBridgeCmd = Join-Path $cliDir 'gemini-bridge.cmd'
    $exposedCli = $cliBridgeExe
    Copy-Item -LiteralPath $bridgeExe -Destination $cliBridgeExe -Force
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
        $pyEsc = $venvPython.Replace('%', '%%')
        $cmdBody = "@echo off`r`n`"$pyEsc`" -m gemini_bridge.cli %*`r`n"
        [System.IO.File]::WriteAllBytes($cliBridgeCmd, [System.Text.Encoding]::ASCII.GetBytes($cmdBody))
        $exposedCli = $cliBridgeCmd
    }
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $pathParts = if ($userPath) { $userPath -split ';' | Where-Object { $_ } } else { @() }
    if ($cliDir -notin $pathParts) {
        [Environment]::SetEnvironmentVariable('Path', (($pathParts + @($cliDir)) -join ';'), 'User')
    }

    $cfPath = $null
    if (!$SkipCloudflared) {
        $cfPath = Ensure-CloudflaredBinary $cliDir
    }

    # 7. Create Desktop Companion shortcut
    $lnkPath = $null
    if ($createShortcut) {
        $desktopPath = [Environment]::GetFolderPath('Desktop')
        if ($desktopPath -and (Test-Path -LiteralPath $desktopPath)) {
            $lnkPath = Join-Path $desktopPath 'Gemini Bridge.lnk'
            $wsh = New-Object -ComObject WScript.Shell
            $sc = $wsh.CreateShortcut($lnkPath)
            $pythonw = Join-Path $venvBin 'pythonw.exe'
            if (Test-Path -LiteralPath $pythonw) {
                $sc.TargetPath = $pythonw
                $sc.Arguments = '-m gemini_bridge.cli app'
            } else {
                $sc.TargetPath = $bridgeExe
                $sc.Arguments = 'app'
            }
            $sc.WorkingDirectory = $env:USERPROFILE
            if ($uiDest) {
                $icoPath = Join-Path $uiDest 'icons\icon.ico'
                if (Test-Path -LiteralPath $icoPath) {
                    $sc.IconLocation = "$icoPath,0"
                }
            }
            $sc.Description = 'Gemini Bridge Desktop Companion'
            $sc.Save()
        }
    }

    Write-Host ''
    Write-Host '============================================================' -ForegroundColor Green
    Write-Host '  Gemini Bridge installation complete!' -ForegroundColor Green
    Write-Host '============================================================' -ForegroundColor Green
    Write-Host "  CLI:        $exposedCli"
    if ($cfPath) {
        Write-Host "  Tunnel:     $cfPath"
    }
    if ($lnkPath) {
        Write-Host "  Shortcut:   $lnkPath"
    }
    if ($extReady) {
        Write-Host "  Extension:  $chromiumExtDir"
        if ($hasFixedKey) {
            Write-Host "  Chrome ID:  $manifestChromeId (fixed & pre-registered)"
        }
    }
    Write-Host ''
    Write-Host 'Next steps:' -ForegroundColor Cyan
    if ($useDesktop) {
        Write-Host '  1. Double-click "Gemini Bridge" on your Desktop (or run "gemini-bridge app" in a new terminal).'
        Write-Host '     Add your project folder, start the tunnel, and copy the /mcp URL into Gemini.'
    } else {
        Write-Host '  1. Open a new terminal and run: gemini-bridge add "D:\your-project" ; gemini-bridge tunnel'
    }
    if ($extReady) {
        if ($hasFixedKey) {
            Write-Host '  2. (Optional, for Chrome/Edge/Brave web UI) Open chrome://extensions -> enable Developer mode'
            Write-Host "     -> Load unpacked -> select: $chromiumExtDir"
            Write-Host '     (No need to copy the Extension ID; it is already pre-registered!)'
        } else {
            Write-Host '  2. (Optional, for Chrome/Edge/Brave web UI) Open chrome://extensions -> enable Developer mode'
            Write-Host "     -> Load unpacked -> select: $chromiumExtDir"
            Write-Host '     Then register its Extension ID with: gemini-bridge install-host --chrome-id <ID>'
        }
    }
    Write-Host ''

    if ($Launch -and $useDesktop) {
        Write-Step 'Launching Gemini Bridge Desktop Companion...'
        $pythonw = Join-Path $venvBin 'pythonw.exe'
        if (Test-Path -LiteralPath $pythonw) {
            Start-Process -FilePath $pythonw -ArgumentList '-m', 'gemini_bridge.cli', 'app' -WorkingDirectory $env:USERPROFILE
        } else {
            Start-Process -FilePath $bridgeExe -ArgumentList 'app' -WorkingDirectory $env:USERPROFILE
        }
    }
} finally {
    if (Test-Path -LiteralPath $tempDir) {
        Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
