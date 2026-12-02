param(
    [Parameter(Mandatory = $true)][string]$PdfPath,
    [Parameter(Mandatory = $true)][string]$Pages,
    [string]$RendererPath = 'pdftoppm.exe'
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]

$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object {
        $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and
        $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'
    } |
    Select-Object -First 1

function Wait-WinRtOperation($Operation, [type]$ResultType) {
    $task = $asTask.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    return $task.GetAwaiter().GetResult()
}

$language = [Windows.Globalization.Language]::new('zh-Hans-CN')
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
if ($null -eq $engine) {
    throw 'The Windows Simplified Chinese OCR language pack is unavailable.'
}

$source = (Resolve-Path -LiteralPath $PdfPath).Path
$renderer = (Get-Command -Name $RendererPath -CommandType Application).Source
$pageNumbers = foreach ($value in ($Pages -split ',')) {
    $page = 0
    if (-not [int]::TryParse($value, [ref]$page) -or $page -lt 1) {
        throw "Invalid PDF page number: $value"
    }
    $page
}

$results = [System.Collections.Generic.List[object]]::new()
$directory = Join-Path ([System.IO.Path]::GetTempPath()) ('regulation-ocr-' + [guid]::NewGuid())
$null = New-Item -ItemType Directory -Path $directory
try {
    $prefix = Join-Path $directory 'page'
    $image = "$prefix.png"
    $maximumDimension = [Math]::Min(3000, [int][Windows.Media.Ocr.OcrEngine]::MaxImageDimension)
    foreach ($page in ($pageNumbers | Sort-Object -Unique)) {
        & $renderer -f $page -l $page -scale-to $maximumDimension -singlefile -gray -png $source $prefix | Out-Null
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $image -PathType Leaf)) {
            throw "Cannot render PDF page $page."
        }

        $storage = Wait-WinRtOperation ([Windows.Storage.StorageFile]::GetFileFromPathAsync($image)) ([Windows.Storage.StorageFile])
        $stream = Wait-WinRtOperation ($storage.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        try {
            $decoder = Wait-WinRtOperation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Wait-WinRtOperation (
                $decoder.GetSoftwareBitmapAsync(
                    [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
                    [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied
                )
            ) ([Windows.Graphics.Imaging.SoftwareBitmap])
            try {
                $recognized = Wait-WinRtOperation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                $text = ($recognized.Lines | ForEach-Object { $_.Text }) -join [Environment]::NewLine
                $results.Add(@{ page = $page; text = $text })
            } finally {
                $bitmap.Dispose()
            }
        } finally {
            $stream.Dispose()
        }
        Remove-Item -LiteralPath $image
    }
    ConvertTo-Json -InputObject $results.ToArray() -Compress
} finally {
    [System.IO.Directory]::Delete($directory, $true)
}
