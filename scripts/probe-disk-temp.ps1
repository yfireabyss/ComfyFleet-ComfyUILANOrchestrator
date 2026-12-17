$ErrorActionPreference = 'Continue'

Write-Output '=== MSFT_PhysicalDisk（Windows 自带，带温度） ==='
try {
    Get-PhysicalDisk | ForEach-Object {
        Write-Output ("  {0} | {1} | Temp={2}C | Bus={3} | Size={4}" -f `
            $_.DeviceId, $_.FriendlyName, $_.Temperature, $_.BusType, $_.Size)
    }
} catch {
    Write-Output "  失败: $($_.Exception.Message)"
}

Write-Output ''
Write-Output '=== 盘符 → 物理磁盘 → 编号 ==='
Get-CimInstance Win32_LogicalDisk -Filter "DriveType=3" | ForEach-Object {
    $letter = $_.DeviceID
    $part = Get-CimAssociatedInstance -InputObject $_ -ResultClassName Win32_DiskPartition -ErrorAction SilentlyContinue
    $part | ForEach-Object {
        $disk = Get-CimAssociatedInstance -InputObject $_ -ResultClassName Win32_DiskDrive -ErrorAction SilentlyContinue
        Write-Output ("  {0} -> Index={1} 型号={2}" -f $letter, $disk.Index, $disk.Model)
    }
}

Write-Output ''
Write-Output '=== Win32_DiskDrive 列表 ==='
Get-CimInstance Win32_DiskDrive | ForEach-Object {
    Write-Output ("  Index={0} 型号={1} 接口={2} 序列号={3}" -f $_.Index, $_.Model, $_.InterfaceType, $_.SerialNumber.Trim())
}
