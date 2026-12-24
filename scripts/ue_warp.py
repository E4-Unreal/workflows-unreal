"""고정한 버전의 WARP(CPU 렌더러) DLL 준비. ue_screens.py·ue_config.py 전용 모듈."""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
import time
import urllib.error
import zipfile
from pathlib import Path
from typing import NamedTuple
from urllib.request import urlopen

DLL_NAME = "d3d10warp.dll"  # 이름이 다르면 D3D12 가 시스템 판을 따로 불러옴
DLL_ENTRY = f"build/native/bin/x64/{DLL_NAME}"
MAX_PACKAGE_BYTES = 256 * 1024 * 1024
ATTEMPTS = 3
TIMEOUT_SECONDS = 60

sleep = time.sleep


class WarpError(RuntimeError):
    """WARP DLL 준비 실패."""


class Package(NamedTuple):
    """NuGet 패키지와 그 안 x64 DLL 의 SHA256."""

    nupkg: str
    dll: str


# 쓸 수 있는 버전. 추가할 때는 NuGet 원본에서 받은 파일의 해시와 라이선스 확인 필요
PACKAGES = {
    "1.0.23": Package(
        nupkg="700769c2beeea43561f0a0e4337532fbd712be37db8a005ab72f17823f34f3f5",
        dll="8b8b327d7c8afad4b0af38a0720b218194947e861d3bf2853bfb79c45d40377d",
    ),
}


def package_url(version: str) -> str:
    """NuGet 원본 주소."""
    name = "microsoft.direct3d.warp"
    return f"https://api.nuget.org/v3-flatcontainer/{name}/{version}/{name}.{version}.nupkg"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch(url: str) -> bytes:
    """크기 상한 안에서 내려받기. 일시적인 오류만 재시도."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urlopen(url, timeout=TIMEOUT_SECONDS) as response:
                data: bytes = response.read(MAX_PACKAGE_BYTES + 1)
        except OSError as exc:  # URLError·시간 초과 포함
            permanent = isinstance(exc, urllib.error.HTTPError) and exc.code < 500
            if permanent or attempt == ATTEMPTS:
                raise WarpError(f"WARP 내려받기 실패: {url} ({exc})") from exc
            sleep(2**attempt)
            continue
        if len(data) > MAX_PACKAGE_BYTES:
            raise WarpError(f"WARP 내려받기 실패: {url} 크기 초과")
        return data
    raise AssertionError("도달 불가")


def _verified(path: Path, expected: str) -> bool:
    try:
        return _sha256(path.read_bytes()) == expected
    except FileNotFoundError:
        return False


def prepare(version: str, cache: Path) -> Path:
    """캐시의 DLL 경로. 해시가 맞는 파일이 없을 때만 내려받아 교체."""
    package = PACKAGES[version]
    path = cache / version / DLL_NAME
    if _verified(path, package.dll):
        return path

    data = fetch(package_url(version))
    if _sha256(data) != package.nupkg:
        raise WarpError(f"WARP {version} 검증 실패: 패키지 SHA256 불일치 ({_sha256(data)})")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        dll = archive.read(DLL_ENTRY)
    if _sha256(dll) != package.dll:
        raise WarpError(f"WARP {version} 검증 실패: DLL SHA256 불일치 ({_sha256(dll)})")

    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(dll)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return path
