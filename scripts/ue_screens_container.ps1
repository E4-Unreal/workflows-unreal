# Windows 컨테이너 안에서 기준 화면 촬영. 값은 명령 문자열 대신 환경 변수로만 받음
#   UE_SCREENS_ARGS     엔진 인자 한 줄 (ue_screens.py engine-args 출력)
#   UE_SCREENS_OUT      PNG 폴더
#   UE_SCREENS_MINUTES  촬영 시간 제한(분)
#   UE_SCREENS_WARP     있으면 시스템 판 대신 쓸 WARP DLL
#   UE_SCREENS_TARGET, UE_SCREENS_PROJECT  있으면 촬영 전에 에디터 빌드
# 종료 코드: 0 정상, 21 WARP 없음, 22 시간 초과, 23 PNG 없음, 그 밖은 빌드 실패
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$engine = 'C:\UnrealEngine\Engine'

$warp = if ($env:UE_SCREENS_WARP) { $env:UE_SCREENS_WARP } else { 'C:\Windows\System32\d3d10warp.dll' }
if (-not (Test-Path $warp)) { Write-Host "STOP $warp missing"; exit 21 }
Write-Host "WARP $((Get-Item $warp).VersionInfo.FileVersion) $warp"

# 이미지에 Media Foundation 이 없어 켜져 있으면 엔진 시작 실패
$plugin = "$engine\Plugins\Runtime\WindowsMoviePlayer\WindowsMoviePlayer.uplugin"
if (Test-Path $plugin) {
  $json = Get-Content $plugin -Raw -Encoding utf8 | ConvertFrom-Json
  $json.EnabledByDefault = $false
  $json | ConvertTo-Json -Depth 10 | Set-Content $plugin -Encoding ascii
}

$watch = [Diagnostics.Stopwatch]::StartNew()
if ($env:UE_SCREENS_TARGET) {
  $ubt = Join-Path $env:APPDATA 'Unreal Engine\UnrealBuildTool'
  New-Item -ItemType Directory -Force -Path $ubt | Out-Null
  @'
<?xml version="1.0" encoding="utf-8" ?>
<Configuration xmlns="https://www.unrealengine.com/BuildConfiguration">
  <ParallelExecutor>
    <MemoryPerActionBytes>2147483648</MemoryPerActionBytes>
  </ParallelExecutor>
</Configuration>
'@ | Set-Content -Path (Join-Path $ubt 'BuildConfiguration.xml') -Encoding utf8
  & "$engine\Build\BatchFiles\Build.bat" $env:UE_SCREENS_TARGET Win64 Development "-Project=$env:UE_SCREENS_PROJECT" -WaitMutex -NoUBA
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  Write-Host "TIME build $([int]$watch.Elapsed.TotalSeconds)s"
  $watch.Restart()
}

function Get-ShotCount { (Get-ChildItem $env:UE_SCREENS_OUT -Filter *.png | Measure-Object).Count }

$log = Join-Path $env:UE_SCREENS_OUT 'ue.log'
$stdout = Join-Path $env:UE_SCREENS_OUT 'stdout.log'
$minutes = [int]$env:UE_SCREENS_MINUTES
$start = @{
  FilePath               = "$engine\Binaries\Win64\UnrealEditor-Cmd.exe"
  ArgumentList           = $env:UE_SCREENS_ARGS
  RedirectStandardOutput = $stdout
}
# 모든 시도가 시간 제한 하나를 나눠 씀. 횟수는 ue_screens.py MAX_ATTEMPTS 와 같은 값
$maxAttempts = 5
foreach ($attempt in 1..$maxAttempts) {
  $process = Start-Process @start -PassThru -NoNewWindow
  $null = $process.Handle # 없으면 종료 코드를 읽지 못함
  while ($true) {
    $left = $minutes * 60000 - $watch.ElapsedMilliseconds
    if ($process.WaitForExit([int][Math]::Max(0, [Math]::Min(60000, $left)))) { break }
    Write-Host "RUN $([int]$watch.Elapsed.TotalSeconds)s shots=$(Get-ShotCount)"
    if ($watch.Elapsed.TotalMinutes -ge $minutes) {
      taskkill /F /T /PID $process.Id | Out-Null
      Write-Host "STOP timeout ${minutes}m shots=$(Get-ShotCount) attempt=$attempt"
      exit 22
    }
  }
  $shots = Get-ShotCount
  # 엔진 종료 코드는 성공해도 0 이 아닐 수 있어 표시만
  Write-Host "TIME capture $([int]$watch.Elapsed.TotalSeconds)s exit=$($process.ExitCode) shots=$shots attempt=$attempt"

  # 캐시 서버가 파일을 닫은 뒤 재시도하거나 컨테이너 종료
  $waited = 0
  while ((Get-Process zenserver -ErrorAction SilentlyContinue) -and $waited -lt 60) {
    Start-Sleep -Seconds 2
    $waited += 2
  }
  if ($attempt -eq $maxAttempts -or $watch.Elapsed.TotalMinutes -ge $minutes) { break }
  # WARP 장치 제거로 끊겼거나 종료 기록 없이 끊겼을 때만 처음부터 재시도. ue_screens.py 와 같은 조건
  if (-not (Test-Path $log)) { break }
  $removed = Select-String -Path $log -Pattern 'DEVICE_REMOVED|GPU crash detected' -CaseSensitive -Quiet
  $ended = Select-String -Path $log -Pattern 'RequestExit|Fatal error|Assertion failed|Critical error|Unhandled Exception|Log file closed' -CaseSensitive -Quiet
  if ($ended -and -not $removed) { break }
  Write-Host "RETRY $(if ($removed) { 'WARP device removed' } else { 'log cut off' })"
  Remove-Item (Join-Path $env:UE_SCREENS_OUT '*.png')
  foreach ($file in $log, $stdout) {
    Copy-Item $file ($file -replace '\.log$', "-attempt$attempt.log")
    Remove-Item $file -ErrorAction SilentlyContinue
  }
}

if ($shots -eq 0) {
  if (Test-Path $log) { Get-Content $log -Tail 60 -Encoding utf8 | ForEach-Object { Write-Host $_ } }
  exit 23
}
exit 0
