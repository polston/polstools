$clock = [Diagnostics.Stopwatch]::StartNew()
$ErrorActionPreference = 'Stop'
$neutral = ''
if ($args.Length -ge 2 -and $args[0] -ceq '--harness' -and $args[1] -ceq 'antigravity') { $neutral = '{}' }
$result = $neutral
$child = $null
# Run every access to the setup directory and interpreter in a disposable process.
$worker = {
    $ErrorActionPreference = 'Stop'
    $root = $env:P_HOOK_ROOT
    $archive = Join-Path $root 'setup.pyz'
    if ([IO.File]::GetAttributes($archive) -band [IO.FileAttributes]::ReparsePoint) { throw 'linked archive' }
    $pinFile = Join-Path $root 'python.pin'
    if ([IO.File]::GetAttributes($pinFile) -band [IO.FileAttributes]::ReparsePoint) { throw 'linked pin' }
    $pin = [IO.File]::ReadAllText($pinFile)
    if ($pin -cne $env:P_HOOK_PIN) { throw 'pin changed' }
    if (-not [IO.Path]::IsPathRooted($pin) -or -not [IO.File]::Exists($pin) -or -not [IO.File]::Exists($archive)) { throw 'missing pin or archive' }
    if ([IO.File]::GetAttributes($pin) -band [IO.FileAttributes]::ReparsePoint) { throw 'linked interpreter' }
    foreach ($ancestor in $root, [IO.Path]::GetDirectoryName($pin)) {
        $directory = [IO.DirectoryInfo]::new($ancestor)
        while ($null -ne $directory) {
            if ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'linked directory' }
            $path = $directory.FullName
            if ($directory.Name -eq '.git' -or (Test-Path -LiteralPath (Join-Path $path '.git'))) { throw 'Git checkout' }
            if ([IO.File]::Exists((Join-Path $path 'HEAD')) -and
                ([IO.Directory]::Exists((Join-Path $path 'objects')) -or [IO.File]::Exists((Join-Path $path 'commondir')))) { throw 'Git metadata' }
            $directory = $directory.Parent
        }
    }
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $pin
    $info.Arguments = '-I -S -B "' + $archive + '" supervise --harness ' + $env:P_HOOK_HARNESS + ' --installation-key ' + $env:P_HOOK_KEY
    $info.WorkingDirectory = $root
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    # Redirect one stream so Process.Start also passes the worker's stdin
    # and stdout handles to the windowless interpreter.
    $info.RedirectStandardError = $true
    if ([Diagnostics.Stopwatch]::GetTimestamp() -ge [long]$env:P_HOOK_DEADLINE) { exit 1 }
    $python = [Diagnostics.Process]::Start($info)
    $errors = $python.StandardError.ReadToEndAsync()
    $python.WaitForExit()
    exit $python.ExitCode
}
try {
    if ($args.Length -ne 4 -or $args[0] -cne '--harness' -or $args[2] -cne '--installation-key' -or $args[1] -cnotmatch '^(claude|codex|antigravity)$' -or $args[3] -cnotmatch '^[0-9a-f]{32}$') { throw 'invalid registration' }
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = [IO.Path]::Combine($PSHOME, 'powershell.exe')
    $info.WorkingDirectory = $PSHOME
    $info.Arguments = '-NoProfile -NonInteractive -EncodedCommand ' + [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($worker.ToString()))
    $info.EnvironmentVariables['P_HOOK_ROOT'] = $PSScriptRoot
    $info.EnvironmentVariables['P_HOOK_PIN'] = '__POLSTOOLS_PIN__'
    $start = [Diagnostics.Stopwatch]::GetTimestamp() - $clock.ElapsedTicks
    $info.EnvironmentVariables['P_HOOK_DEADLINE'] = [long]($start + 1.9 * [Diagnostics.Stopwatch]::Frequency)
    $info.EnvironmentVariables['P_HOOK_HARNESS'] = $args[1]
    $info.EnvironmentVariables['P_HOOK_KEY'] = $args[3]
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $child = [Diagnostics.Process]::Start($info)
    $output = $child.StandardOutput.ReadToEndAsync()
    $errors = $child.StandardError.ReadToEndAsync()
    if ($child.WaitForExit([Math]::Max(0, 1900 - [int]$clock.ElapsedMilliseconds)) -and $child.ExitCode -eq 0 -and $output.Wait([Math]::Max(0, 1900 - [int]$clock.ElapsedMilliseconds))) {
        $result = $output.Result
    }
} catch {} finally {
    if ($null -ne $child) {
        try {
            if (-not $child.HasExited) {
                $kill = [Diagnostics.ProcessStartInfo]::new()
                $kill.FileName = [IO.Path]::Combine([Environment]::SystemDirectory, 'taskkill.exe')
                $kill.WorkingDirectory = $PSHOME
                $kill.Arguments = "/PID $($child.Id) /T /F"
                $kill.UseShellExecute = $false
                $kill.CreateNoWindow = $true
                $kill.RedirectStandardOutput = $true
                $kill.RedirectStandardError = $true
                [Diagnostics.Process]::Start($kill).Dispose()
            }
        } catch { try { $child.Kill() } catch {} }
        $child.Dispose()
    }
}
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::Write($result)
exit 0
