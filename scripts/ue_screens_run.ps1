# 러너에서 화면 테스트 컨테이너 실행 (ue-ci.yml·ue-screens-cache.yml 공용)
#   환경 변수: IMAGE, CONTAINER_BASE, CONFIG_JSON, REPO_NAME, SCREENS_DIR(작업 폴더)
#   결과: SCREENS_DIR\out(리포트·로그), SCREENS_DIR\ddc(셰이더 캐시 사본). 종료 코드는 ue_screens_container.ps1 과 같음
param([switch]$Build, [switch]$FreshIfLarge)
$ErrorActionPreference = "Stop"
$cfg = $env:CONFIG_JSON | ConvertFrom-Json
if (-not $cfg.screens.filter) {
  Write-Host "::error title=ue_screens::[screens] 에 filter 필요 (exec·baseline 촬영 방식은 지원 종료)"
  exit 2
}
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

# docker 에 이름만 넘겨 값이 명령 문자열을 거치지 않게 함
$env:UE_SCREENS_TARGET = if ($Build) { "$($cfg.project_name)Editor" } else { "" }
$env:UE_SCREENS_PROJECT = "C:\workspace\" + $cfg.uproject.Replace('/', '\')
$name = "$env:CONTAINER_BASE-screens"
$dockerArgs = @(
  "run", "--rm", "--name", $name,
  "-v", "${work}:C:\workspace",
  "-v", "${out}:C:\screens-out",
  "-v", "${ddc}:C:\screens-ddc",
  "-v", "${PSScriptRoot}:C:\ue-scripts:ro",
  "-e", "UE-LocalDataCachePath=C:\screens-ddc",
  "-e", "CONFIG_JSON", "-e", "UE_SCREENS_TARGET", "-e", "UE_SCREENS_PROJECT",
  "-e", "UE_SCREENS_OUT=C:\screens-out",
  "-w", "C:\workspace",
  $env:IMAGE,
  "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "C:\ue-scripts\ue_screens_container.ps1"
)
docker rm -f $name *> $null
& docker @dockerArgs
exit $LASTEXITCODE
