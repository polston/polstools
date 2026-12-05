$ErrorActionPreference = 'Stop'
$neutral = ''
if ($args.Length -ge 2 -and $args[0] -ceq '--harness' -and $args[1] -ceq 'antigravity') { $neutral = '{}' }
$result = $neutral
$child = $null
$clock = [Diagnostics.Stopwatch]::StartNew()
try {
    if ($args.Length -ne 4 -or $args[0] -cne '--harness' -or $args[2] -cne '--installation-key' -or $args[1] -cnotmatch '^(claude|codex|antigravity)$' -or $args[3] -cnotmatch '^[0-9a-f]{32}$') { throw 'invalid registration' }
    $archive = Join-Path $PSScriptRoot 'setup.pyz'
    if ([IO.File]::GetAttributes($archive) -band [IO.FileAttributes]::ReparsePoint) { throw 'linked archive' }
    $pin = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'python.pin'))
    if ($pin -cne '__POLSTOOLS_PIN__') { throw 'pin changed' }
    if (-not [IO.Path]::IsPathRooted($pin) -or -not [IO.File]::Exists($pin) -or -not [IO.File]::Exists($archive)) { throw 'missing pin or archive' }
    if ([IO.File]::GetAttributes($pin) -band [IO.FileAttributes]::ReparsePoint) { throw 'linked interpreter' }
    foreach ($root in $PSScriptRoot, [IO.Path]::GetDirectoryName($pin)) {
        $directory = [IO.DirectoryInfo]::new($root)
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
    $info.Arguments = '-I -S -B "' + $archive + '" supervise --harness ' + $args[1] + ' --installation-key ' + $args[3]
    $info.WorkingDirectory = $PSScriptRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $child = [Diagnostics.Process]::Start($info)
    $output = $child.StandardOutput.ReadToEndAsync()
    $errors = $child.StandardError.ReadToEndAsync()
    if ($child.WaitForExit([Math]::Max(1, 1900 - [int]$clock.ElapsedMilliseconds)) -and $child.ExitCode -eq 0 -and $output.Wait([Math]::Max(1, 1900 - [int]$clock.ElapsedMilliseconds))) {
        $result = $output.Result
    }
} catch {} finally {
    if ($null -ne $child) {
        try { if (-not $child.HasExited) { $child.Kill() } } catch {}
        $child.Dispose()
    }
}
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::Write($result)
exit 0
