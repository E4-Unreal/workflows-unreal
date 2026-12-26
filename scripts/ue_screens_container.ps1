# Windows 컨테이너 안에서 화면 테스트 실행. 값은 명령 문자열 대신 환경 변수로만 받음
#   CONFIG_JSON         ue_config.py 출력
#   UE_SCREENS_OUT      리포트·로그 폴더
#   UE_SCREENS_TARGET, UE_SCREENS_PROJECT  TARGET 이 있으면 실행 전에 에디터 빌드
# 종료 코드: 0 리포트 생성, 1 실행 실패, 3 엔진 파이썬 없음, 21 WARP 없음, 그 밖은 빌드 실패
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$engine = 'C:\UnrealEngine\Engine'

$warp = 'C:\Windows\System32\d3d10warp.dll'
if (-not (Test-Path $warp)) { Write-Host "STOP $warp missing"; exit 21 }
Write-Host "WARP $((Get-Item $warp).VersionInfo.FileVersion)"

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
}

$root = "$engine\Binaries\ThirdParty\Python3"
# 5.9 는 Python3\<판>\Win64, 이전 판은 Python3\Win64
$python = @("$root\Win64\python.exe", "$root\*\Win64\python.exe") |
  ForEach-Object { Get-Item $_ -ErrorAction SilentlyContinue } |
  Select-Object -First 1 -ExpandProperty FullName
if (-not $python) {
  Write-Host "::error title=ue_screens::engine python missing: $root\[<version>\]Win64\python.exe"
  exit 3
}
# 재시도·시간 상한·멈춤 감시는 ue_screens.py 가 담당
& $python -u -B (Join-Path $PSScriptRoot 'ue_screens.py') run --config-env CONFIG_JSON `
  --repo 'C:\workspace' --engine $engine `
  --out $env:UE_SCREENS_OUT --zen-wait 60
$code = $LASTEXITCODE
$log = Join-Path $env:UE_SCREENS_OUT 'ue.log'
if ($code -ne 0 -and (Test-Path $log)) {
  Get-Content $log -Tail 60 -Encoding utf8 | ForEach-Object { Write-Host $_ }
}
exit $code
