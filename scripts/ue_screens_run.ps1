# 러너에서 기준 화면 촬영 컨테이너 실행 (ue-ci.yml·ue-release.yml 공용)
#   환경 변수: IMAGE, CONTAINER_BASE, CONFIG_JSON, REPO_NAME, SCREENS_DIR(작업 폴더)
#   결과: SCREENS_DIR\out(PNG·로그), SCREENS_DIR\ddc(셰이더 캐시 사본). 종료 코드는 ue_screens_container.ps1 과 같음
param([switch]$Build, [switch]$FreshIfLarge)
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

# 버전을 정한 저장소만 그 WARP 를 받아 읽기 전용으로 붙임. 준비하지 못하면 시스템 판으로 넘어가지 않고 실패
$warpArgs = @()
$warpMount = @()
$env:UE_SCREENS_WARP = ""
if ($cfg.screens.warp) {
  $cache = Join-Path $cfg.windows_cache_root "screens-warp"
  $prepared = uv run --script (Join-Path $PSScriptRoot "ue_screens.py") warp --config-env CONFIG_JSON --cache $cache
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  $folder = Split-Path -Parent ($prepared | ConvertFrom-Json).dll
  $env:UE_SCREENS_WARP = "C:\screens-warp\d3d10warp.dll"
  $warpArgs = @("--warp-dll", $env:UE_SCREENS_WARP)
  $warpMount = @("-v", "${folder}:C:\screens-warp:ro")
}

$json = uv run --script (Join-Path $PSScriptRoot "ue_screens.py") engine-args --config-env CONFIG_JSON --workspace "C:\workspace" --out "C:/screens-out" @warpArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
# docker 에 이름만 넘겨 값이 명령 문자열을 거치지 않게 함
$env:UE_SCREENS_ARGS = ($json | ConvertFrom-Json).args
$env:UE_SCREENS_TARGET = if ($Build) { "$($cfg.project_name)Editor" } else { "" }
$env:UE_SCREENS_PROJECT = "C:\workspace\" + $cfg.uproject.Replace('/', '\')
$name = "$env:CONTAINER_BASE-screens"
$dockerArgs = @(
  "run", "--rm", "--name", $name,
  "-v", "${work}:C:\workspace",
  "-v", "${out}:C:\screens-out",
  "-v", "${ddc}:C:\screens-ddc",
  "-v", "${PSScriptRoot}:C:\ue-scripts:ro"
  $warpMount
  "-e", "UE-LocalDataCachePath=C:\screens-ddc",
  "-e", "UE_SCREENS_ARGS", "-e", "UE_SCREENS_TARGET", "-e", "UE_SCREENS_PROJECT", "-e", "UE_SCREENS_WARP",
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
