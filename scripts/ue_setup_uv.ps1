# uv 가 없는 Windows 러너에 설치하고 이후 단계의 PATH 에 추가. 이미 있으면 그대로 사용
param([string]$InstallDir = (Join-Path $HOME ".local\bin"))

$ErrorActionPreference = "Stop"
if (Get-Command uv -ErrorAction SilentlyContinue) {
  Write-Host "uv 있음: $(uv --version)"
  exit 0
}
$exe = Join-Path $InstallDir "uv.exe"
# 지난 실행이 설치했지만 러너 서비스의 PATH 에 없는 경우 다시 받지 않음
if (-not (Test-Path $exe)) {
  $temp = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [IO.Path]::GetTempPath() }
  $installer = Join-Path $temp "uv-install.ps1"
  Invoke-WebRequest -Uri "https://astral.sh/uv/install.ps1" -OutFile $installer -MaximumRetryCount 3 -RetryIntervalSec 5 -TimeoutSec 60
  $env:UV_INSTALL_DIR = $InstallDir
  $env:UV_NO_MODIFY_PATH = "1"
  pwsh -NoProfile -ExecutionPolicy Bypass -File $installer
  if ($LASTEXITCODE -ne 0) { throw "uv 설치 실패: 설치 스크립트 종료 코드 $LASTEXITCODE" }
}
$version = & $exe --version
if ($LASTEXITCODE -ne 0) { throw "uv 실행 실패: $exe" }
if ($env:GITHUB_PATH) { $InstallDir | Out-File -FilePath $env:GITHUB_PATH -Append -Encoding utf8 }
Write-Host "uv 준비: $version ($InstallDir)"
