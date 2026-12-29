# Le o texto de fotos com o leitor do proprio Windows (Windows.Media.Ocr). Nada sai do computador.
# Entrada: arquivo UTF-8 com um caminho de imagem por linha e as palavras (regex) que a foto precisa ter.
# Le uma vez em cada posicao; so rele, em outros tamanhos, a posicao em que as palavras aparecem. Saida: uma linha JSON por foto, giro (0, 90, 180, 270) e tamanho.
param([Parameter(Mandatory = $true)][string]$Lista, [string]$Marcas = '.')
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$metodo = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
function Esperar($operacao, $tipo) {
  $tarefa = $metodo.MakeGenericMethod($tipo).Invoke($null, @($operacao))
  if (-not $tarefa.Wait(20000)) { throw 'O leitor do Windows demorou demais.' }
  $tarefa.Result
}
function Ler($imagem, $alvo, $giro, $maior) {
  $escala = [Math]::Min(4.0, $alvo / $maior)
  $ajuste = New-Object Windows.Graphics.Imaging.BitmapTransform
  $ajuste.ScaledWidth = [uint32]($imagem.PixelWidth * $escala); $ajuste.ScaledHeight = [uint32]($imagem.PixelHeight * $escala)
  $ajuste.InterpolationMode = [Windows.Graphics.Imaging.BitmapInterpolationMode]::Fant
  $ajuste.Rotation = [Windows.Graphics.Imaging.BitmapRotation]$giro
  $mapa = Esperar ($imagem.GetSoftwareBitmapAsync([Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
    [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied, $ajuste, [Windows.Graphics.Imaging.ExifOrientationMode]::RespectExifOrientation,
    [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $texto = Esperar ($leitor.RecognizeAsync($mapa)) ([Windows.Media.Ocr.OcrResult])
  $mapa.Dispose()
  @($texto.Lines | ForEach-Object { [string]$_.Text })
}
function Mostrar($caminho, $giro, $tamanho, $linhas) {
  @{ arquivo = $caminho; giro = $giro * 90; tamanho = $tamanho; linhas = @($linhas) } | ConvertTo-Json -Compress
}
$leitor = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $leitor) { [Console]::Error.WriteLine('SEM_LEITOR'); exit 3 }
foreach ($caminho in [System.IO.File]::ReadAllLines($Lista)) {
  if (-not $caminho.Trim()) { continue }
  try {
    $arquivo = Esperar ([Windows.Storage.StorageFile]::GetFileFromPathAsync($caminho)) ([Windows.Storage.StorageFile])
    $fluxo = Esperar ($arquivo.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $imagem = Esperar ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($fluxo)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $maior = [Math]::Max($imagem.PixelWidth, $imagem.PixelHeight)
    $giros = @()
    foreach ($giro in 0, 1, 2, 3) {
      $linhas = Ler $imagem 1900 $giro $maior
      if (($linhas -join ' ') -match $Marcas) { $giros += $giro; Mostrar $caminho $giro 1900 $linhas }
    }
    foreach ($giro in $giros) {
      foreach ($alvo in 3200, 2400, 1500, 1100) { Mostrar $caminho $giro $alvo (Ler $imagem $alvo $giro $maior) }
    }
    $fluxo.Dispose()
  } catch {
    @{ arquivo = $caminho; erro = [string]$_.Exception.Message } | ConvertTo-Json -Compress
  }
}
