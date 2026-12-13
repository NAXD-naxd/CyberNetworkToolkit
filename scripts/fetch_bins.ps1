# 一键下载第三方二进制到 bin/
#
#   powershell -ExecutionPolicy Bypass -File scripts\fetch_bins.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\fetch_bins.ps1 -Force
#   powershell -ExecutionPolicy Bypass -File scripts\fetch_bins.ps1 -EasyTierZip D:\cache\easytier.zip
#
# 网络慢的话可以先用浏览器手动下好 EasyTier 的 zip，再用 -EasyTierZip 指过来。
param(
    [string]$Dest = "",
    [string]$EasyTierZip = "",
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

if (-not $Dest) {
    $Dest = Join-Path (Split-Path -Parent $PSScriptRoot) "bin"
}
$Dest = [System.IO.Path]::GetFullPath($Dest)
New-Item -ItemType Directory -Force -Path $Dest | Out-Null

$need = @("cloudflared.exe", "easytier-core.exe", "easytier-cli.exe",
          "wintun.dll", "Packet.dll", "WinDivert64.sys")

if (-not $Force) {
    $missing = @($need | Where-Object { -not (Test-Path -LiteralPath (Join-Path $Dest $_)) })
    if ($missing.Count -eq 0) {
        Write-Host "bin/ 里 6 个文件都在了，跳过下载（要重下加 -Force）" -ForegroundColor Green
        exit 0
    }
    Write-Host ("缺少: " + ($missing -join ", ")) -ForegroundColor Yellow
}

# ---------- 1. cloudflared ----------
$cfPath = Join-Path $Dest "cloudflared.exe"
if ($Force -or -not (Test-Path -LiteralPath $cfPath)) {
    $url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    Write-Host "==> 下载 cloudflared" -ForegroundColor Cyan
    Write-Host "    $url"
    Invoke-WebRequest -Uri $url -OutFile $cfPath -TimeoutSec 900
} else {
    Write-Host "cloudflared.exe 已存在，跳过" -ForegroundColor DarkGray
}

# ---------- 2. EasyTier（一个 zip 里带齐 core / cli / 驱动） ----------
$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("et_bins_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
try {
    $zip = $EasyTierZip
    if (-not $zip) {
        Write-Host "==> 查询 EasyTier 最新版本" -ForegroundColor Cyan
        $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/EasyTier/EasyTier/releases/latest" `
            -Headers @{ "User-Agent" = "CyberNetworkToolkit-fetch-bins" } -TimeoutSec 120
        $asset = $rel.assets | Where-Object { $_.name -match 'windows-x86_64.*\.zip$' } | Select-Object -First 1
        if (-not $asset) { throw "EasyTier 最新 release 里没找到 windows-x86_64 的 zip" }
        Write-Host ("    " + $rel.tag_name + " -> " + $asset.name)
        $zip = Join-Path $tmp "easytier.zip"
        Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zip -TimeoutSec 1800
    } elseif (-not (Test-Path -LiteralPath $zip)) {
        throw "指定的 -EasyTierZip 不存在: $zip"
    }

    $extract = Join-Path $tmp "extract"
    Write-Host "==> 解压并挑选文件" -ForegroundColor Cyan
    Expand-Archive -LiteralPath $zip -DestinationPath $extract -Force

    foreach ($name in @("easytier-core.exe", "easytier-cli.exe", "wintun.dll",
                        "Packet.dll", "WinDivert64.sys")) {
        $src = Get-ChildItem -LiteralPath $extract -Recurse -File -Filter $name | Select-Object -First 1
        if (-not $src) { throw "EasyTier 包里没找到 $name" }
        Copy-Item -LiteralPath $src.FullName -Destination (Join-Path $Dest $name) -Force
        Write-Host ("    + " + $name)
    }
} finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# ---------- 3. 校验 ----------
Write-Host "==> 校验" -ForegroundColor Cyan
$bad = @()
foreach ($name in $need) {
    $p = Join-Path $Dest $name
    if (-not (Test-Path -LiteralPath $p)) {
        $bad += "$name（缺失）"
    } elseif ((Get-Item -LiteralPath $p).Length -lt 8KB) {
        $bad += "$name（太小，可能是下载失败）"
    }
}
if ($bad.Count -gt 0) {
    Write-Host ("失败: " + ($bad -join "; ")) -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "全部就位：" -ForegroundColor Green
Get-ChildItem -LiteralPath $Dest -File | Select-Object Name,
    @{ n = "MB"; e = { [math]::Round($_.Length / 1MB, 2) } } | Format-Table -AutoSize
Write-Host "现在可以构建了：python -m PyInstaller CyberNetworkToolkit.spec --noconfirm --clean"
