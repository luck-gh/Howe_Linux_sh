# 为本机 Mihomo 的 text/classical 文件规则集生成管理 IP, 不修改 SSH 或 Clash 配置.
[CmdletBinding()]
param(
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]*$')]
    [string]$SshAlias = 'vps-dama',
    [Parameter(Mandatory)]
    [string]$OutputFile,
    [switch]$Preview
)
$ErrorActionPreference = 'Stop'
$marker = '# howe-clash-management-direct-v1'
$config = @(& ssh.exe -G $SshAlias)
if ($LASTEXITCODE -ne 0) { throw "无法读取 SSH 别名: $SshAlias" }
$hostLines = @($config | Where-Object { $_ -match '^hostname\s+\S+$' })
if ($hostLines.Count -ne 1 -or $config -match '^proxy(?:jump|command)\s+(?!none$)') {
    throw '需要直接连接、且有唯一 HostName 的 SSH 别名.'
}
$endpoint = $hostLines[0] -replace '^hostname\s+', ''
if ($endpoint -ieq $SshAlias -or $endpoint -notmatch '^[A-Za-z0-9][A-Za-z0-9.:-]*$') {
    throw "SSH 别名未设置有效的远端 HostName: $SshAlias"
}
$ip = $null
if ([Net.IPAddress]::TryParse($endpoint, [ref]$ip)) {
    $addresses = @($ip)
} else {
    # 使用 Windows 已配置的解析器, 不把地址送到外部探测服务.
    $addresses = @([Net.Dns]::GetHostAddresses($endpoint))
}
$lines = @($addresses | ForEach-Object {
    $addr = $_
    if ($addr.IsIPv4MappedToIPv6) { $addr = $addr.MapToIPv4() }
    if ([Net.IPAddress]::IsLoopback($addr) -or $addr.Equals([Net.IPAddress]::Any) -or
        $addr.Equals([Net.IPAddress]::IPv6Any) -or $addr.IsIPv6LinkLocal -or
        $addr.IsIPv6Multicast) {
        throw '管理地址解析成了未指定、链路本地、多播或环回地址, 不改旧规则.'
    }
    if ($addr.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork) {
        $bytes = $addr.GetAddressBytes()
        if ($bytes[0] -eq 0 -or $bytes[0] -ge 224 -or
            ($bytes[0] -eq 169 -and $bytes[1] -eq 254)) { throw 'IPv4 地址不可作为管理入口.' }
        "IP-CIDR,$addr/32,no-resolve"
    } elseif ($addr.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetworkV6) {
        "IP-CIDR6,$addr/128,no-resolve"
    }
} | Sort-Object -Unique)
if ($lines.Count -eq 0) { throw '没有可用的管理 IP, 不改旧规则.' }
$content = ((@($marker) + $lines) -join [char]10) + [char]10
if ($Preview) { $content; return }
$full = [IO.Path]::GetFullPath($OutputFile)
$dir = [IO.Path]::GetDirectoryName($full)
if (!(Test-Path -LiteralPath $dir -PathType Container)) { throw '输出目录不存在.' }
$exists = Test-Path -LiteralPath $full
if ($exists) {
    $item = Get-Item -LiteralPath $full -Force
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw '输出必须是本机普通文件.'
    }
    $old = @(Get-Content -LiteralPath $full -Encoding utf8)
    if ($old.Count -lt 2 -or $old[0] -cne $marker -or
        @($old | Select-Object -Skip 1 | Where-Object {
            $_ -cnotmatch '^(IP-CIDR,[0-9.]+/32|IP-CIDR6,[0-9a-fA-F:]+/128),no-resolve$'
        }).Count -gt 0) {
        throw '该文件不是本脚本的完整输出, 不覆盖.'
    }
    if ([IO.File]::ReadAllText($full) -ceq $content) { '管理直连规则未变化'; return }
}
$tmp = Join-Path $dir ('.howe-clash-' + [Guid]::NewGuid().ToString('N') + '.tmp')
try {
    [IO.File]::WriteAllText($tmp, $content, [Text.UTF8Encoding]::new($false))
    if ($exists) {
        $rollback = "$tmp.old"
        [IO.File]::Replace($tmp, $full, $rollback)
        Remove-Item -LiteralPath $rollback
    }
    else { [IO.File]::Move($tmp, $full) }
} finally {
    if (Test-Path -LiteralPath $tmp -PathType Leaf) { Remove-Item -LiteralPath $tmp -Force }
}
'管理直连规则已更新'
