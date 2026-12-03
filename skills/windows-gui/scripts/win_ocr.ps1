param(
    [Parameter(Mandatory = $true)]
    [string]$ImagePath,
    [string]$Lang = "zh-Hans-CN"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime

# Helper to await WinRT IAsyncOperation<T> in Windows PowerShell 5.1
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRT($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

# Load required WinRT types
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$fullPath = (Resolve-Path -LiteralPath $ImagePath).Path

$file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($fullPath)) ([Windows.Storage.StorageFile])
$stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$engine = $null
if ($Lang -and $Lang -ne "auto") {
    $langObj = [Windows.Globalization.Language]::new($Lang)
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($langObj)) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
    }
}
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) {
    throw "No supported Windows OCR engine found for language '$Lang'."
}

$ocrResult = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

$linesOut = @()
foreach ($line in $ocrResult.Lines) {
    $wordsOut = @()
    $minX = [double]::PositiveInfinity
    $minY = [double]::PositiveInfinity
    $maxX = [double]::NegativeInfinity
    $maxY = [double]::NegativeInfinity

    foreach ($w in $line.Words) {
        $r = $w.BoundingRect
        $x = [math]::Round($r.X, 1)
        $y = [math]::Round($r.Y, 1)
        $width = [math]::Round($r.Width, 1)
        $height = [math]::Round($r.Height, 1)
        if ($r.X -lt $minX) { $minX = $r.X }
        if ($r.Y -lt $minY) { $minY = $r.Y }
        if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
        if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
        $wordsOut += [ordered]@{
            text = $w.Text
            x = $x
            y = $y
            w = $width
            h = $height
        }
    }

    if ($wordsOut.Count -gt 0) {
        $linesOut += [ordered]@{
            text = $line.Text
            x = [math]::Round($minX, 1)
            y = [math]::Round($minY, 1)
            w = [math]::Round($maxX - $minX, 1)
            h = [math]::Round($maxY - $minY, 1)
            words = $wordsOut
        }
    }
}

$stream.Dispose()

$payload = [ordered]@{
    ok = $true
    lang = $engine.RecognizerLanguage.LanguageTag
    image_width = $bitmap.PixelWidth
    image_height = $bitmap.PixelHeight
    text = $ocrResult.Text
    lines = $linesOut
}

$payload | ConvertTo-Json -Depth 6 -Compress
