# 러너에서 기준 화면 촬영 컨테이너 실행 (ue-ci.yml·ue-screens-cache.yml 공용)
#   환경 변수: IMAGE, CONTAINER_BASE, CONFIG_JSON, REPO_NAME, SCREENS_DIR(작업 폴더)
#   결과: SCREENS_DIR\out(PNG·로그), SCREENS_DIR\ddc(셰이더 캐시 사본). 종료 코드는 ue_screens_container.ps1 과 같음
#   -WaitFor: 이 표시 파일(빌드 완료)이 생기면 app 을 SCREENS_DIR\work 로 복사해 그 사본에서 촬영
param([switch]$Build, [switch]$FreshIfLarge, [string]$WaitFor)
$ErrorActionPreference = "Stop"
$minutes = 40
$cfg = $env:CONFIG_JSON | ConvertFrom-Json
$work = Join-Path $env:GITHUB_WORKSPACE "app"
$out = Join-Path $env:SCREENS_DIR "out"
$ddc = Join-Path $env:SCREENS_DIR "ddc"
if (Test-Path $env:SCREENS_DIR) { Remove-Item -Recurse -Force $env:SCREENS_DIR }
New-Item -ItemType Directory -Force -Path $out, $ddc | Out-Null

# 원본 캐시는 컨테이너에 붙이지 않고 사본만 사용
if ($cfg.cache_ddc) {
  $restore = @("--root", $cfg.windows_cache_root, "--repo-name", $env:REPO_NAME, "--work", $ddc)
  if ($FreshIfLarge) { $restore += "--fresh-if-large" }
  uv run --script (Join-Path $PSScriptRoot "ue_screens_cache.py") restore @restore
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$json = uv run --script (Join-Path $PSScriptRoot "ue_screens.py") engine-args --config-env CONFIG_JSON --workspace "C:\workspace" --out "C:/screens-out"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
# docker 에 이름만 넘겨 값이 명령 문자열을 거치지 않게 함
$env:UE_SCREENS_ARGS = ($json | ConvertFrom-Json).args
$env:UE_SCREENS_TARGET = if ($Build) { "$($cfg.project_name)Editor" } else { "" }
$env:UE_SCREENS_PROJECT = "C:\workspace\" + $cfg.uproject.Replace('/', '\')
$name = "$env:CONTAINER_BASE-screens"

# 테스트 엔진과 같은 폴더에 쓰지 않게 사본에서 촬영. 셰이더 캐시 준비는 컴파일 중에 끝냄
if ($WaitFor) {
  $waiting = [Diagnostics.Stopwatch]::StartNew()
  while (-not (Test-Path $WaitFor)) {
    # 상한은 test-win64 job 제한과 같음. 빌드 실패·취소 때는 호출부가 이 프로세스를 끝냄
    if ($waiting.Elapsed.TotalMinutes -ge 150) { Write-Host "STOP build marker timeout"; exit 1 }
    Start-Sleep -Seconds 1
  }
  $copying = [Diagnostics.Stopwatch]::StartNew()
  $copy = Join-Path $env:SCREENS_DIR "work"
  # 테스트가 쓰거나 잠그는 폴더와 빌드 중간 결과는 제외. /XJ: 링크·정션을 따라가지 않음
  robocopy $work $copy /E /XJ /XD .git TestResults .ue-local-ddc .ue-ci-home Saved Intermediate /R:1 /W:1 /NP /NFL /NDL /NJH /NJS | Out-Null
  if ($LASTEXITCODE -ge 8) { Write-Host "STOP copy failed $LASTEXITCODE"; exit 1 }
  $projDir = Split-Path -Path $cfg.uproject.Replace('/', '\') -Parent
  $assets = if ($projDir) { Join-Path $projDir "Intermediate\CachedAssetRegistry" } else { "Intermediate\CachedAssetRegistry" }
  if (Test-Path (Join-Path $work $assets)) {
    robocopy (Join-Path $work $assets) (Join-Path $copy $assets) /E /XJ /R:1 /W:1 /NP /NFL /NDL /NJH /NJS | Out-Null
    # 테스트 엔진이 쓰는 중이면 캐시 없이 시작
    if ($LASTEXITCODE -ge 8) { Remove-Item -Recurse -Force (Join-Path $copy $assets) -ErrorAction SilentlyContinue }
  }
  $bytes = (Get-ChildItem $copy -Recurse -File -Force | Measure-Object Length -Sum).Sum
  $drive = (Get-Item $copy).PSDrive
  Write-Host ("TIME copy {0}s size={1:N0}MB free={2:N0}GB" -f [int]$copying.Elapsed.TotalSeconds, ($bytes / 1MB), ($drive.Free / 1GB))
  $work = $copy
}

$dockerArgs = @(
  "run", "--rm", "--name", $name,
  "-v", "${work}:C:\workspace",
  "-v", "${out}:C:\screens-out",
  "-v", "${ddc}:C:\screens-ddc",
  "-v", "${PSScriptRoot}:C:\ue-scripts:ro",
  "-e", "UE-LocalDataCachePath=C:\screens-ddc",
  "-e", "UE_SCREENS_ARGS", "-e", "UE_SCREENS_TARGET", "-e", "UE_SCREENS_PROJECT",
  "-e", "UE_SCREENS_OUT=C:\screens-out", "-e", "UE_SCREENS_MINUTES=$minutes",
  "-w", "C:\workspace",
  $env:IMAGE,
  "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "C:\ue-scripts\ue_screens_container.ps1"
)
docker rm -f $name *> $null
& docker @dockerArgs
$code = $LASTEXITCODE
$failed = @(Get-ChildItem $out -Filter "ue-attempt*.log").Count
if ($failed -gt 0) {
  Write-Host "::warning title=ue_screens::엔진이 도중에 끊겨 $failed 번 다시 촬영 (실패한 로그: ue-attempt*.log)"
}
exit $code
