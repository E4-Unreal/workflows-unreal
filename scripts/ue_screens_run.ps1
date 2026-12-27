# 러너에서 화면 테스트 컨테이너 실행 (ue-ci.yml·ue-screens-cache.yml 공용)
#   환경 변수: IMAGE, CONTAINER_BASE, CONFIG_JSON, REPO_NAME, SCREENS_DIR(작업 폴더)
#   선택(공유 캐시): UE_CACHE_ENDPOINT, UE_CACHE_ACCESS_KEY, UE_CACHE_SECRET_KEY. 없으면 러너 캐시만 사용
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
  $script = Join-Path $PSScriptRoot "ue_screens_cache.py"
  # 빈 값은 PowerShell 이 인자에서 빼므로 `이름=값` 한 토큰으로 전달
  $restore = @(
    "--root", $cfg.windows_cache_root, "--repo-name", $env:REPO_NAME, "--work", $ddc,
    "--endpoint=$env:UE_CACHE_ENDPOINT"
  )
  if ($FreshIfLarge) { $restore += "--fresh-if-large" }
  $result = uv run --script $script restore @restore
  if ($LASTEXITCODE -ne 0) {
    # boto3 를 받지 못한 경우. 패키지 없이 다시 실행하면 러너 캐시로 진행
    Write-Host "::warning title=ue_screens::캐시 복원 실패(종료 코드 $LASTEXITCODE), 패키지 없이 다시 시도"
    Remove-Item -Recurse -Force $ddc -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $ddc | Out-Null
    $result = uv run --no-project python $script restore @restore
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  }
  $restored = $result | ConvertFrom-Json
  $line = "화면 셰이더 캐시: 출처 {0}, {1:N2} GB, 준비 {2}초" -f $restored.source, ($restored.bytes / 1GB), $restored.seconds
  Write-Host $line
  if ($env:GITHUB_STEP_SUMMARY) { $line | Out-File -FilePath $env:GITHUB_STEP_SUMMARY -Append -Encoding utf8 }
}
# PR 코드가 도는 컨테이너에 키가 넘어가지 않게 캐시 설정과 무관하게 제거
Remove-Item Env:UE_CACHE_ACCESS_KEY, Env:UE_CACHE_SECRET_KEY -ErrorAction SilentlyContinue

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
