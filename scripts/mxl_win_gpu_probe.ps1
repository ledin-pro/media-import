# Use only public audio here: the executable's diagnostic output can include text.
param(
  [Parameter(Mandatory=$true)][string]$Engine,
  [Parameter(Mandatory=$true)][string]$Model,
  [Parameter(Mandatory=$true)][string]$PublicWav,
  [Parameter(Mandatory=$true)][string]$RunRoot,
  [string]$Adapter = 'AMD Radeon(TM) Graphics'
)
$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath $RunRoot) { throw 'Use a new run root.' }
New-Item -ItemType Directory -Path $RunRoot | Out-Null
$wav = Join-Path $RunRoot 'sample.wav'
Copy-Item -LiteralPath $PublicWav -Destination $wav
$stdout = Join-Path $RunRoot 'stdout.txt'
$stderr = Join-Path $RunRoot 'stderr.txt'
$arguments = @('-m', ('"' + $Model + '"'), '-gpu', ('"' + $Adapter + '"'), '-l','ru','-t','8','-d','60000','-ovtt', ('"' + $wav + '"'))
$p = Start-Process -FilePath $Engine -ArgumentList $arguments -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
$values = @()
try {
  for ($i=0; $i -lt 30 -and !$p.HasExited; $i++) {
    $obs = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine -Filter "Name LIKE 'pid_$($p.Id)_%'"
    foreach ($engine in $obs) {
      if ($engine.UtilizationPercentage -gt 0) {
        $values += [pscustomobject]@{Engine=$engine.Name;Pct=$engine.UtilizationPercentage}
      }
    }
    Start-Sleep -Milliseconds 250
    $p.Refresh()
  }
  if (!$p.WaitForExit(90000)) { throw 'GPU probe timed out' }
} finally {
  if (!$p.HasExited) { Stop-Process -Id $p.Id }
}
$active = @($values | Group-Object Engine | ForEach-Object {
  [pscustomobject]@{Engine=$_.Name;ActiveSamples=$_.Count;PeakRaw=($_.Group | Measure-Object Pct -Maximum).Maximum}
})
$backend = @(Get-Content $stderr | Select-String -Pattern 'Using GPU|Loaded .*GPU tensors|GPU Tasks' | ForEach-Object { $_.Line })
$vtt = Join-Path $RunRoot 'sample.vtt'
$valid = (Test-Path -LiteralPath $vtt) -and (Get-Content $vtt -TotalCount 1) -match '^WEBVTT'
$result = [pscustomobject]@{ActiveCounters=$active;Backend=$backend;VttPresent=$valid}
$result | ConvertTo-Json -Depth 5
if (!$valid -or !$active.Count -or $backend.Count -lt 2) { exit 1 }
