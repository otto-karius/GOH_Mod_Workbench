[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Version,

    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$contractScript = "scripts/check_release_contract.py"

function Invoke-UvCommand {
    param([string[]]$CommandArgs)

    & uv @CommandArgs
    if ($LASTEXITCODE -ne 0) {
        throw "命令失败（退出码 $LASTEXITCODE）：uv $($CommandArgs -join ' ')"
    }
}

$savedFlags = $env:CARGO_ENCODED_RUSTFLAGS
Push-Location $projectRoot
try {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "未找到 uv。请先安装 uv，并在新的终端中运行本脚本。"
    }
    foreach ($required in @("pyproject.toml", $contractScript, "packaging/build_exe.py")) {
        if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
            throw "项目文件不完整，缺少：$required"
        }
    }

    Write-Host "同步构建依赖..."
    Invoke-UvCommand @("sync", "--frozen", "--group", "build")

    . ./scripts/release_paths.ps1
    Invoke-UvCommand @("run", "--no-sync", "maturin", "develop", "--locked", "--release", "--features", "extension-module", "-m", "native/Cargo.toml")
    $versionArgs = @("run", "--frozen", "python", $contractScript)
    if (-not [string]::IsNullOrWhiteSpace($Version)) {
        $versionArgs += @("--version", $Version)
    }
    $versionArgs += "--print-version"
    $versionOutput = & uv @versionArgs
    if ($LASTEXITCODE -ne 0) {
        throw "发布版本预检失败，请先阅读上方错误。"
    }
    $resolvedVersion = ($versionOutput | Select-Object -Last 1).Trim()
    if ([string]::IsNullOrWhiteSpace($resolvedVersion)) {
        throw "发布版本预检没有返回版本号。"
    }

    $bundleName = "GOH_Mod_Workbench_v$($resolvedVersion)_Portable"
    $bundleDir = Join-Path "dist" $bundleName
    $zipPath = Join-Path "dist" "$bundleName.zip"
    $checksumPath = "$zipPath.sha256"
    $setup = "dist/GOH_Mod_Workbench_v$($resolvedVersion)_Setup.exe"
    $existing = @(
        @($bundleDir, $zipPath, $checksumPath, $setup, "$setup.sha256") |
            Where-Object { Test-Path -LiteralPath $_ }
    )
    if ($existing.Count -gt 0 -and -not $Force) {
        $paths = $existing -join [Environment]::NewLine
        throw "当前版本已有发布产物，为防止误覆盖已停止：`n$paths`n如确认要替换它们，请加 -Force。"
    }

    Write-Host "开始构建 $resolvedVersion（复用 packaging/build_exe.py）..."
    Invoke-UvCommand @(
        "run", "--frozen", "--group", "build", "python",
        "packaging/build_exe.py", "--portable-zip", "--inno-setup"
    )

    Write-Host "校验发布 ZIP、SHA-256 和内部布局..."
    Invoke-UvCommand @(
        "run", "--frozen", "--group", "build", "python", $contractScript,
        "--version", $resolvedVersion, "--verify-artifacts"
    )

    Write-Host ""
    Write-Host "本机发布文件已生成，尚未上传："
    Write-Host "  版本：$resolvedVersion"
    Write-Host "  ZIP：$((Resolve-Path -LiteralPath $zipPath).Path)"
    Write-Host "  SHA-256：$((Resolve-Path -LiteralPath $checksumPath).Path)"
    Write-Host ""
    Write-Host "下一步：按 docs/github-release.md 在 GitHub Releases 上传两种安装形式及各自的校验文件。"
}
finally {
    $env:CARGO_ENCODED_RUSTFLAGS = $savedFlags
    Pop-Location
}
