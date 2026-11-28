<#
.SYNOPSIS
    重置 GOH Mod Workbench 或游戏 Mod 目录上历史遗留的 Windows 低完整性（Low Mandatory Level）与 DENY(DC) 权限标记。

.DESCRIPTION
    先将目标路径现有 ACL 备份至 $BackupDir，随后关闭异常低完整性继承、移除 Everyone 的拒绝删除子项规则，
    并将目录及内部文件恢复为标准 Windows Medium 完整性级别（仅修改权限标记，不改动任何文件正文内容）。
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$TargetPath,

    [Parameter(Mandatory = $false)]
    [string]$BackupDir = (Join-Path $env:TEMP "goh_acl_backup")
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $TargetPath)) {
    throw "目标路径不存在: $TargetPath"
}

$resolved = (Resolve-Path -LiteralPath $TargetPath).Path
if (-not (Test-Path -LiteralPath $BackupDir)) {
    New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null
}

$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$safeName = ([System.IO.Path]::GetFileName($resolved) -replace '[^A-Za-z0-9_\-\.]', '_')
if ([string]::IsNullOrWhiteSpace($safeName)) {
    $safeName = "root"
}
$backupFile = Join-Path $BackupDir "${safeName}_${stamp}.acl"

function Invoke-IcaclsChecked {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Arguments,
        [Parameter(Mandatory = $true)]
        [string]$ActionName
    )
    $output = & icacls @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        $text = ($output | Out-String).Trim()
        throw "${ActionName}失败（退出码 $LASTEXITCODE）：$text"
    }
    return ($output | Out-String)
}

Write-Output "1/4 备份现有 ACL 到: $backupFile"
Invoke-IcaclsChecked -Arguments @($resolved, "/save", $backupFile, "/T", "/C", "/Q") -ActionName "备份现有 ACL" | Out-Null

$currentAcl = Invoke-IcaclsChecked -Arguments @($resolved) -ActionName "读取当前 ACL"
$hasInheritedAnomaly = ($currentAcl -split "`r?`n") | Where-Object {
    ($_ -match '\(I\)' -and $_ -match 'DENY') -or
    ($_ -match '\(I\)' -and $_ -match 'Low Mandatory Level')
}

if ($hasInheritedAnomaly) {
    Write-Output "2/4 检测到从父目录继承的异常标记，解除继承并保留显式权限..."
    Invoke-IcaclsChecked -Arguments @($resolved, "/inheritance:d", "/Q") -ActionName "解除异常继承" | Out-Null
} else {
    Write-Output "2/4 父目录继承干净，保持现有标准父目录继承..."
}

Write-Output "3/4 清除遗留 Everyone 拒绝规则（DENY）并重建标准 Medium 完整性..."
Invoke-IcaclsChecked -Arguments @($resolved, "/remove:d", "Everyone", "/T", "/C", "/Q") -ActionName "移除 Everyone DENY" | Out-Null
Invoke-IcaclsChecked -Arguments @($resolved, "/setintegritylevel", "Medium", "/T", "/C", "/Q") -ActionName "递归重置 Medium 完整性" | Out-Null
Invoke-IcaclsChecked -Arguments @($resolved, "/setintegritylevel", "(OI)(CI)Medium", "/Q") -ActionName "设置目录继承 Medium 完整性" | Out-Null

Write-Output "4/4 验证修复后权限结果："
& icacls $resolved
if ($LASTEXITCODE -ne 0) {
    throw "验证 icacls 读取失败（退出码 $LASTEXITCODE）"
}
