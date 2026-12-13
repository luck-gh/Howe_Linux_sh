$ErrorActionPreference = 'Stop'
$helper = Join-Path (Split-Path -Parent $PSScriptRoot) 'ai_stack\Update-ClashManagementDirect.ps1'
$dir = Join-Path ([IO.Path]::GetTempPath()) ('howe-management-rule-test-' + [Guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $dir)
$file = Join-Path $dir 'managed.txt'
$other = Join-Path $dir 'personal.txt'
$global:HoweRuleTestEndpoint = '192.0.2.18'
function ssh.exe {
    if ($args.Count -ne 2 -or $args[0] -cne '-G' -or $args[1] -cne 'demohost') {
        throw '意外的 SSH 参数'
    }
    $global:LASTEXITCODE = 0
    "hostname $global:HoweRuleTestEndpoint"
}
function Check($condition, $context) {
    if (!$condition) { throw $context }
}
try {
    & $helper -SshAlias demohost -OutputFile $file | Out-Null
    Check (([IO.File]::ReadAllText($file)).Contains('IP-CIDR,192.0.2.18/32,no-resolve')) '首次生成失败'
    $global:HoweRuleTestEndpoint = '198.51.100.17'
    & $helper -SshAlias demohost -OutputFile $file | Out-Null
    $next = [IO.File]::ReadAllText($file)
    Check ($next.Contains('IP-CIDR,198.51.100.17/32,no-resolve') -and !$next.Contains('192.0.2.18')) '地址变更未替换旧规则'
    $again = & $helper -SshAlias demohost -OutputFile $file
    Check ($again -ceq '管理直连规则未变化') '重复执行发生不必要写入'
    $global:HoweRuleTestEndpoint = '127.0.0.1'
    $rejected = $false
    try { & $helper -SshAlias demohost -OutputFile $file | Out-Null } catch { $rejected = $true }
    Check ($rejected -and [IO.File]::ReadAllText($file) -ceq $next) '无效地址没有保留旧规则'
    $global:HoweRuleTestEndpoint = '2001:db8::2'
    Check ((& $helper -SshAlias demohost -OutputFile $file -Preview).Contains('IP-CIDR6,2001:db8::2/128,no-resolve')) 'IPv6 预览失败'
    Check ([IO.File]::ReadAllText($file) -ceq $next) '预览修改了规则文件'
    [IO.File]::WriteAllText($other, 'personal configuration')
    $rejected = $false
    try { & $helper -SshAlias demohost -OutputFile $other | Out-Null } catch { $rejected = $true }
    Check ($rejected -and [IO.File]::ReadAllText($other) -ceq 'personal configuration') '不应覆盖个人配置'
    'MANAGEMENT_RULE_TEST_OK'
} finally {
    foreach($p in @($file, $other)) {
        if(Test-Path -LiteralPath $p -PathType Leaf) { Remove-Item -LiteralPath $p }
    }
    Remove-Item -LiteralPath $dir
}
