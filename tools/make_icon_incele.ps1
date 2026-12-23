# Ambar İnceleme simgesini üretir: icon_incele.png (256 px) ve çok boyutlu icon_incele.ico
# Ambar simgesiyle aynı aile (yuvarlak kare + ambar), ayırt edici yanı mavi zemin ve büyüteç.
# Kullanım: powershell -ExecutionPolicy Bypass -File tools\make_icon_incele.ps1
param([string]$Out = (Join-Path $PSScriptRoot ".."))
Add-Type -AssemblyName System.Drawing

function RoundRect($x, $y, $w, $h, $r) {
    $p = New-Object Drawing.Drawing2D.GraphicsPath
    $p.AddArc($x, $y, $r, $r, 180, 90); $p.AddArc($x + $w - $r, $y, $r, $r, 270, 90)
    $p.AddArc($x + $w - $r, $y + $h - $r, $r, $r, 0, 90); $p.AddArc($x, $y + $h - $r, $r, $r, 90, 90)
    $p.CloseFigure(); return $p
}
function C($hex) { return [Drawing.ColorTranslator]::FromHtml($hex) }
function P($x, $y) { New-Object Drawing.Point $x, $y }

$S = 256
$bmp = New-Object Drawing.Bitmap $S, $S
$g = [Drawing.Graphics]::FromImage($bmp)
$g.SmoothingMode = 'AntiAlias'; $g.PixelOffsetMode = 'HighQuality'
$g.Clear([Drawing.Color]::Transparent)

# Zemin: mavi degrade (Ambar'ın kehribarından ayrışsın)
$zemin = New-Object Drawing.Drawing2D.LinearGradientBrush (P 0 0), (P $S $S), (C '#38bdf8'), (C '#0b4f8a')
$g.FillPath($zemin, (RoundRect 8 8 240 240 64))

$koyu = C '#0d2340'
$beyaz = [Drawing.Brushes]::White

# Ambar silueti (küçük, sol alt): kaynağın yedek olduğunu belli eder
$govde = [Drawing.Point[]]@((P 34 140), (P 50 110), (P 82 96), (P 114 110), (P 130 140), (P 130 200), (P 34 200))
$g.FillPolygon($beyaz, $govde)
$cati = New-Object Drawing.Pen $koyu, 12
$cati.StartCap = 'Round'; $cati.EndCap = 'Round'; $cati.LineJoin = 'Round'
$g.DrawLines($cati, [Drawing.Point[]]@((P 28 146), (P 48 108), (P 82 92), (P 116 108), (P 136 146)))
$g.FillPath((New-Object Drawing.SolidBrush $koyu), (RoundRect 66 146 32 54 9))

# Büyüteç: inceleme simgesi (beyaz halka + koyu iç çizgi, sağ üstte)
$cember = New-Object Drawing.Rectangle 118, 46, 102, 102
$g.FillEllipse((New-Object Drawing.SolidBrush ([Drawing.Color]::FromArgb(235, 255, 255, 255))), $cember)
$halka = New-Object Drawing.Pen $koyu, 16
$g.DrawEllipse($halka, $cember)

# Sap
$sap = New-Object Drawing.Pen $koyu, 26
$sap.StartCap = 'Round'; $sap.EndCap = 'Round'
$g.DrawLine($sap, 142, 130, 120, 152)
$sapIc = New-Object Drawing.Pen ([Drawing.Color]::FromArgb(255, 255, 255, 255)), 10
$sapIc.StartCap = 'Round'; $sapIc.EndCap = 'Round'
$g.DrawLine($sapIc, 141, 131, 123, 149)

# Mercekteki liste çizgileri (kayıtların incelenmesi)
$satir = New-Object Drawing.Pen (C '#0b4f8a'), 11
$satir.StartCap = 'Round'; $satir.EndCap = 'Round'
$g.DrawLine($satir, 146, 80, 194, 80)
$g.DrawLine($satir, 146, 100, 194, 100)
$g.DrawLine($satir, 146, 120, 176, 120)

$bmp.Save((Join-Path $Out "icon_incele.png"), [Drawing.Imaging.ImageFormat]::Png)

# Çok boyutlu ICO (PNG gömülü)
$boyutlar = 256, 128, 64, 48, 32, 24, 16
$pngler = foreach ($b in $boyutlar) {
    $k = New-Object Drawing.Bitmap $b, $b
    $kg = [Drawing.Graphics]::FromImage($k)
    $kg.InterpolationMode = 'HighQualityBicubic'; $kg.SmoothingMode = 'AntiAlias'; $kg.PixelOffsetMode = 'HighQuality'
    $kg.DrawImage($bmp, 0, 0, $b, $b)
    $ms = New-Object IO.MemoryStream
    $k.Save($ms, [Drawing.Imaging.ImageFormat]::Png)
    , $ms.ToArray()
}
$fs = [IO.File]::Create((Join-Path $Out "icon_incele.ico"))
$w = New-Object IO.BinaryWriter $fs
$w.Write([uint16]0); $w.Write([uint16]1); $w.Write([uint16]$boyutlar.Count)
$ofs = 6 + 16 * $boyutlar.Count
for ($i = 0; $i -lt $boyutlar.Count; $i++) {
    $b = $boyutlar[$i]; $wh = if ($b -ge 256) { 0 } else { $b }
    $w.Write([byte]$wh); $w.Write([byte]$wh); $w.Write([byte]0); $w.Write([byte]0)
    $w.Write([uint16]1); $w.Write([uint16]32)
    $w.Write([uint32]$pngler[$i].Length); $w.Write([uint32]$ofs)
    $ofs += $pngler[$i].Length
}
foreach ($p in $pngler) { $w.Write($p) }
$w.Close()
Write-Host "icon_incele.png ve icon_incele.ico olusturuldu: $Out"
