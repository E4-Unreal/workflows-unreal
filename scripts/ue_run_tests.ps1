# Windows 컨테이너 안에서 엔진에 든 파이썬으로 ue_run_tests.py 실행 (ue-ci.yml·ue-release.yml 공용)
#   환경 변수: UE_TEST_PROJECT, UE_TEST_FILTER, UE_TEST_RESULTS
#   종료 코드: ue_run_tests.py 와 같음 (엔진 파이썬이 없으면 3)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$engine = 'C:\UnrealEngine\Engine'
$root = "$engine\Binaries\ThirdParty\Python3"
# 5.9 는 Python3\<판>\Win64, 이전 판은 Python3\Win64
$python = @("$root\Win64\python.exe", "$root\*\Win64\python.exe") |
  ForEach-Object { Get-Item $_ -ErrorAction SilentlyContinue } |
  Select-Object -First 1 -ExpandProperty FullName
if (-not $python) {
  Write-Host "::error title=ue_run_tests::engine python missing: $root\[<version>\]Win64\python.exe"
  exit 3
}
& $python -u -B (Join-Path $PSScriptRoot 'ue_run_tests.py') --engine $engine `
  --project $env:UE_TEST_PROJECT --filter $env:UE_TEST_FILTER --results $env:UE_TEST_RESULTS
exit $LASTEXITCODE
