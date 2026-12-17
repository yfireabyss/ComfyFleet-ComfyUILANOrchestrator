$ErrorActionPreference = 'Continue'

# 生成「盘符 → 物理盘型号」的映射，写成 JSON。
#
# 为什么不在 Python 里做：
# pywin32 的动态 COM 包装取不到关联类（Win32_LogicalDiskToPartition 等），
# `logical.associations(...)` 直接报 <unknown>.associations。
# 但 PowerShell 的 Get-CimAssociatedInstance 完全正常 ——
# 所以这一步交给 PowerShell 做一次，结果缓存成 JSON 给 Python 读。

$map = @{}

try {
    $logicalDisks = Get-CimInstance Win32_LogicalDisk -Filter "DriveType=3"
    foreach ($logical in $logicalDisks) {
        $letter = $logical.DeviceID
        $partitions = Get-CimAssociatedInstance -InputObject $logical `
            -ResultClassName Win32_DiskPartition -ErrorAction SilentlyContinue
        foreach ($partition in $partitions) {
            $drives = Get-CimAssociatedInstance -InputObject $partition `
                -ResultClassName Win32_DiskDrive -ErrorAction SilentlyContinue
            foreach ($drive in $drives) {
                $model = $drive.Model
                if ($model) {
                    $map[$letter] = $model.Trim()
                    break
                }
            }
            if ($map.ContainsKey($letter)) { break }
        }
    }
} catch {
    Write-Output "关联查询失败: $($_.Exception.Message)"
}

$outPath = $args[0]
if (-not $outPath) { $outPath = 'E:\06-Python\worker\data\disk-map.json' }

$dir = Split-Path -Parent $outPath
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }

$map | ConvertTo-Json -Compress | Set-Content -Path $outPath -Encoding UTF8

Write-Output "盘符映射："
foreach ($key in ($map.Keys | Sort-Object)) {
    Write-Output "  $key -> $($map[$key])"
}
Write-Output "已写入 $outPath"
