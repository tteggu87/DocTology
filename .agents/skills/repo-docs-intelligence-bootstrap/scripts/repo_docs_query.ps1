[CmdletBinding(PositionalBinding = $true)]
param(
    [string]$Command,

    [string]$Value,

    [string]$RepoRoot = ".",
    [string]$Database,
    [switch]$Terms,
    [string]$Limit = "0",
    [string]$Hops = "2",
    [string]$Sqlite = "sqlite3.exe"
)

$ErrorActionPreference = "Stop"
trap {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 2
}
if ($Command -notin @("search", "traverse")) {
    throw "repo docs query error: command must be search or traverse"
}
if ([string]::IsNullOrWhiteSpace($Value)) {
    throw "repo docs query error: value must contain a non-whitespace character"
}
[int]$limitValue = 0
[int]$hopsValue = 0
if (-not [int]::TryParse($Limit, [ref]$limitValue)) {
    throw "repo docs query error: limit must be an integer"
}
if (-not [int]::TryParse($Hops, [ref]$hopsValue)) {
    throw "repo docs query error: hops must be an integer"
}

if ($Command -eq "search") {
    if ($limitValue -eq 0) { $limitValue = 10 }
    if ($limitValue -lt 1 -or $limitValue -gt 100) {
        throw "repo docs query error: limit must be between 1 and 100"
    }
    $mode = if ($Terms) { "terms" } else { "literal" }
    $sqlPath = Join-Path $PSScriptRoot "repo_docs_search.sql"
} else {
    if ($Terms) {
        throw "repo docs query error: -Terms is valid only for search"
    }
    if ($limitValue -eq 0) { $limitValue = 12 }
    if ($limitValue -lt 1 -or $limitValue -gt 12) {
        throw "repo docs query error: limit must be between 1 and 12"
    }
    if ($hopsValue -lt 1 -or $hopsValue -gt 2) {
        throw "repo docs query error: hops must be between 1 and 2"
    }
    $sqlPath = Join-Path $PSScriptRoot "repo_docs_traverse.sql"
}

$repoPath = (Resolve-Path -LiteralPath $RepoRoot).Path
if ([string]::IsNullOrWhiteSpace($Database)) {
    $databasePath = Join-Path $repoPath "state/repo_docs_index.sqlite"
} elseif ([IO.Path]::IsPathRooted($Database)) {
    $databasePath = $Database
} else {
    $databasePath = Join-Path $repoPath $Database
}
$databasePath = [IO.Path]::GetFullPath($databasePath)
if (-not (Test-Path -LiteralPath $databasePath -PathType Leaf)) {
    throw "repo docs query error: derived index is missing; run rebuild"
}

$sqliteCommand = Get-Command $Sqlite -CommandType Application -ErrorAction SilentlyContinue
if ($null -eq $sqliteCommand) {
    throw "repo docs query error: sqlite3.exe is required for the native fast path"
}

$utf8 = [Text.UTF8Encoding]::new($false)
$initPath = if ([IO.Path]::DirectorySeparatorChar -eq '\') { "NUL" } else { "/dev/null" }

function Invoke-ReadOnlySqlite([string]$SqlScript) {
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $sqliteCommand.Source
    if ($startInfo.PSObject.Properties["ArgumentList"]) {
        $startInfo.ArgumentList.Add("-batch")
        $startInfo.ArgumentList.Add("-init")
        $startInfo.ArgumentList.Add($initPath)
        $startInfo.ArgumentList.Add("-readonly")
        $startInfo.ArgumentList.Add($databasePath)
    } else {
        # A Windows file path cannot contain double quotes or end in a separator.
        $startInfo.Arguments = '-batch -init {0} -readonly "{1}"' -f $initPath, $databasePath
    }
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardInput = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = $utf8
    $startInfo.StandardErrorEncoding = $utf8

    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    try {
        $restoreInputEncoding = $null
        if ($startInfo.PSObject.Properties["StandardInputEncoding"]) {
            $startInfo.StandardInputEncoding = $utf8
        } else {
            # .NET Framework uses Console.InputEncoding and can emit its BOM during Start().
            $consoleInputEncoding = [Console]::InputEncoding
            if ($consoleInputEncoding.GetPreamble().Length -gt 0) {
                [Console]::InputEncoding = $utf8
                $restoreInputEncoding = $consoleInputEncoding
            }
        }
        try {
            [void]$process.Start()
        } finally {
            if ($null -ne $restoreInputEncoding) {
                [Console]::InputEncoding = $restoreInputEncoding
            }
        }

        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $bytes = $utf8.GetBytes($SqlScript)
        $process.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
        $process.StandardInput.Close()
        $process.WaitForExit()
        [Console]::Error.Write($stderr.Result)
        return [PSCustomObject]@{ Output = $stdout.Result; ExitCode = $process.ExitCode }
    } finally {
        $process.Dispose()
    }
}

$schema = Invoke-ReadOnlySqlite ".headers off`n.mode list`nSELECT value FROM index_metadata WHERE key = 'schema_version';`n"
if ($schema.ExitCode -ne 0) {
    throw "repo docs query error: derived index is malformed; run rebuild"
}
if ($schema.Output.Trim() -ne "repo-docs-heading-index-v3") {
    throw "repo docs query error: derived index schema is incompatible; run rebuild"
}

$hex = [BitConverter]::ToString($utf8.GetBytes($Value)).Replace("-", "")
if ($Command -eq "search") {
    $parameters = @(
        ".parameter set :query `"CAST(X'$hex' AS TEXT)`"",
        ".parameter set :mode $mode"
    )
} else {
    $parameters = @(
        ".parameter set :start `"CAST(X'$hex' AS TEXT)`"",
        ".parameter set :hops $hopsValue"
    )
}

$sqlPathForSqlite = $sqlPath.Replace("\", "/").Replace('"', '\"')
$lines = @(".parameter init") + $parameters + @(
    ".parameter set :limit $limitValue",
    ".read `"$sqlPathForSqlite`""
)

$queryResult = Invoke-ReadOnlySqlite (($lines -join "`n") + "`n")
if ($queryResult.ExitCode -ne 0) {
    [Console]::Error.WriteLine("repo docs query error: native SQLite query failed")
    exit 2
}
$output = $queryResult.Output.TrimEnd()
try {
    $payload = ConvertFrom-Json -InputObject $output
} catch {
    throw "repo docs query error: native SQLite returned invalid JSON"
}
if ($payload -isnot [PSCustomObject]) {
    throw "repo docs query error: native SQLite returned invalid JSON"
}
if ([Console]::IsOutputRedirected -and [Console]::OutputEncoding.CodePage -ne $utf8.CodePage) {
    # Preserve Unicode JSON values when a legacy host encodes redirected output.
    $output = [regex]::Replace($output, '[^\x00-\x7F]', {
        param($match)
        '\u{0:x4}' -f [int][char]$match.Value
    })
}
Write-Output $output
if ($null -ne $payload.error) {
    exit 2
}
exit 0
