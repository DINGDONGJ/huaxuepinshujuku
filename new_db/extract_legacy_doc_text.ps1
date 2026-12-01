param(
    [Parameter(Mandatory = $true)][string]$SourceDirectory,
    [Parameter(Mandatory = $true)][string]$InputPath,
    [Parameter(Mandatory = $true)][string]$OutputPath
)

$ErrorActionPreference = 'Stop'
$sourceRoot = (Resolve-Path -LiteralPath $SourceDirectory).Path.TrimEnd('\')
$encoding = New-Object System.Text.UTF8Encoding($false)
$writer = New-Object System.IO.StreamWriter($OutputPath, $false, $encoding)
$word = $null

try {
    $word = New-Object -ComObject KWPS.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    try {
        $word.AutomationSecurity = 3
    } catch {
    }

    $relativePaths = Get-Content -LiteralPath $InputPath -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($relativePath in $relativePaths) {
        $document = $null
        try {
            $document = $word.Documents.Open((Join-Path $sourceRoot $relativePath), $false, $true, $false)
            $record = [ordered]@{
                relative_path = $relativePath
                content = $document.Content.Text
                error = $null
            }
        } catch {
            $record = [ordered]@{
                relative_path = $relativePath
                content = ''
                error = $_.Exception.Message
            }
        } finally {
            if ($document) {
                $document.Close($false)
                [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($document)
            }
        }

        $writer.WriteLine(($record | ConvertTo-Json -Compress))
    }
} finally {
    $writer.Close()
    if ($word) {
        $word.Quit()
        [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($word)
    }
}
