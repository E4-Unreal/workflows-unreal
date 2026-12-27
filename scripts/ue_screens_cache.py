#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["boto3>=1.35"]
# ///
"""화면 촬영용 셰이더 캐시의 복사(restore)·원본 교체(save)·갱신 필요 판정(fresh) CLI.

주소(--endpoint)와 두 키(UE_CACHE_ACCESS_KEY·UE_CACHE_SECRET_KEY)가 모두 있으면 러너들이 함께 쓰는
S3 캐시를 우선 사용. 버킷 안 경로는 screens-ddc/<저장소>/latest.json 과 같은 폴더의 .tar 묶음.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, NamedTuple

import ue_artifacts

CACHE_NAME = "screens-ddc"
REPO_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
COPY_ATTEMPTS = 3
RETRY_SECONDS = 5.0
MAX_CACHE_BYTES = 20 * 1024**3  # 넘으면 다음 저장 때 빈 캐시에서 다시 시작
MAX_KEY_AGE_SECONDS = 7 * 86400  # 해시에 없는 입력(C++ 의 셰이더 조합 등)의 반영 상한
# 셰이더 컴파일 결과를 바꾸는 파일. Config 폴더는 위치와 무관하게 포함
SHADER_SUFFIXES = (".usf", ".ush", ".uasset", ".umap", ".uproject", ".uplugin")
SUBMODULE_RE = re.compile(r"^.([0-9a-f]{40,64}) (.*?)(?: \([^()]*\))?$")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

SHARED_BUCKET = "ue-cache"
SHARED_KEEP = 2  # 최신을 포함해 남길 묶음 수
SHARED_SECONDS = 180  # latest.json 조회부터 묶음 받기까지의 상한
ACCESS_ENV = "UE_CACHE_ACCESS_KEY"
SECRET_ENV = "UE_CACHE_SECRET_KEY"
CHUNK_BYTES = 256 * 1024  # 느린 연결에서도 마감 시각을 자주 확인할 크기
MAX_LATEST_BYTES = 64 * 1024
KEY_RE = re.compile(r"(?:[0-9a-f]{64})?")  # 키 판정에 실패한 저장은 빈 키
SHA256_RE = re.compile(r"[0-9a-f]{64}")

sleep = time.sleep
now = time.time
clock = time.monotonic
make_client = ue_artifacts._make_s3_client


class Shared(NamedTuple):
    """공유 캐시 위치. 키는 환경 변수에만 존재."""

    endpoint: str
    bucket: str


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _redact(text: str) -> str:
    """오류 문구에 섞인 키 값 제거."""
    for name in (ACCESS_ENV, SECRET_ENV):
        if value := os.environ.get(name, "").strip():
            text = text.replace(value, "***")
    return text


def _cause(exc: Exception) -> str:
    """예외 요약. 자르기 전에 키를 가려 일부도 남기지 않음."""
    return _redact(f"{type(exc).__name__}: {exc}")[:300]


def _annotate(level: str, message: str) -> None:
    line = " ".join(_redact(message).split()).replace("%", "%25")
    print(f"::{level} title=ue_screens_cache::{line}", file=sys.stderr)


def _warn(message: str) -> None:
    _annotate("warning", message)


def _remove(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _size(path: Path) -> int:
    return sum(file.stat().st_size for file in path.rglob("*") if file.is_file())


def _copy(source: Path, target: Path) -> None:
    """폴더 복사. 다른 프로세스가 잡은 파일은 잠시 뒤 처음부터 다시 시도."""
    for attempt in range(1, COPY_ATTEMPTS + 1):
        try:
            _remove(target)
            shutil.copytree(source, target)
            return
        except OSError as exc:
            if attempt == COPY_ATTEMPTS:
                raise
            _warn(f"캐시 복사 재시도 {attempt}/{COPY_ATTEMPTS - 1}: {str(exc)[:300]}")
            sleep(RETRY_SECONDS)


def _paths(cache_root: Path, repo_name: str) -> tuple[Path, Path, Path]:
    current = cache_root / CACHE_NAME / repo_name
    return current, current.with_name(f"{repo_name}.new"), current.with_name(f"{repo_name}.prev")


def _key_path(cache_root: Path, repo_name: str) -> Path:
    return cache_root / CACHE_NAME / f"{repo_name}.key.json"


def _git_lines(repo: Path, separator: str, *args: str) -> list[str]:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        timeout=120,
        creationflags=CREATE_NO_WINDOW,
    )
    return [line for line in done.stdout.decode("utf-8", "surrogateescape").split(separator) if line]


def _is_shader_input(path: str) -> bool:
    name = path.casefold()
    return name.endswith(SHADER_SUFFIXES) or "config" in name.split("/")[:-1]


def input_key(repo: Path, screens: Any, image_id: str) -> str:
    """셰이더 입력의 해시. git 트리의 blob sha 를 써서 파일은 읽지 않음."""
    if not image_id:
        raise ValueError("이미지 ID 없음")
    tree = _git_lines(repo, "\0", "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    submodules = []
    for line in _git_lines(repo, "\n", "submodule", "status", "--recursive"):
        matched = SUBMODULE_RE.match(line.rstrip("\r"))
        if not matched:
            raise ValueError(f"서브모듈 상태 형식 오류: {line!r}")
        submodules.append(matched.groups())
    material = {
        "files": [entry for entry in tree if _is_shader_input(entry.partition("\t")[2])],
        "submodules": submodules,
        "screens": screens,
        "image": image_id,
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode("ascii")).hexdigest()


def _stale_reason(cache_root: Path, repo_name: str, key: str) -> str:
    """저장된 캐시를 다시 만들어야 하는 이유. 최신이면 빈 문자열."""
    current, _, _ = _paths(cache_root, repo_name)
    if not current.is_dir():
        return "저장된 캐시 없음"
    path = _key_path(cache_root, repo_name)
    if not path.is_file():
        return "저장된 키 없음"
    return _record_stale_reason(json.loads(path.read_text(encoding="utf-8")), key)


def _record_stale_reason(record: dict[str, Any], key: str) -> str:
    if record["key"] != key:
        return "셰이더 입력 변경"
    age = now() - float(record["saved_at"])
    if not 0 <= age <= MAX_KEY_AGE_SECONDS:
        return f"저장 뒤 {age / 86400:.1f}일 경과"
    return ""


def _shared_config(endpoint: str, bucket: str) -> Shared | None:
    """공유 캐시 설정. 주소와 두 키가 모두 있을 때만 사용."""
    keys = [bool(os.environ.get(name, "").strip()) for name in (ACCESS_ENV, SECRET_ENV)]
    endpoint = endpoint.strip()
    if endpoint and all(keys):
        return Shared(endpoint, bucket)
    if any(keys):
        _warn(f"공유 캐시 설정 불완전, 로컬 캐시만 사용: 주소·{ACCESS_ENV}·{SECRET_ENV} 모두 필요")
    return None


def _shared_client(shared: Shared, **options: int) -> Any:
    return make_client(
        shared.endpoint, access_envs=(ACCESS_ENV,), secret_envs=(SECRET_ENV,), **options
    )


def _reader(shared: Shared) -> Any:
    """받기용 클라이언트. 서버가 응답하지 않으면 빨리 포기."""
    return _shared_client(shared, connect_timeout=5, read_timeout=30, max_attempts=2)


def _prefix(repo_name: str) -> str:
    return f"{CACHE_NAME}/{repo_name}/"


def _is_archive(name: Any, repo_name: str) -> bool:
    pattern = re.escape(_prefix(repo_name)) + r"[A-Za-z0-9_.-]+\.tar"
    return isinstance(name, str) and re.fullmatch(pattern, name) is not None


def _is_number(value: Any, kinds: type | tuple[type, ...]) -> bool:
    return isinstance(value, kinds) and not isinstance(value, bool) and value >= 0


def _check_latest(record: Any, repo_name: str) -> dict[str, Any]:
    """latest.json 형식 확인. 외부 입력이라 다른 경로·형식은 거부."""
    if not isinstance(record, dict):
        raise ValueError("latest.json 형식 오류: 객체 아님")
    key, digest, saved_at = (record.get(name) for name in ("key", "sha256", "saved_at"))
    checks = {
        "object": _is_archive(record.get("object"), repo_name),
        "key": isinstance(key, str) and KEY_RE.fullmatch(key) is not None,
        "sha256": isinstance(digest, str) and SHA256_RE.fullmatch(digest) is not None,
        "bytes": _is_number(record.get("bytes"), int),
        "saved_at": _is_number(saved_at, (int, float)) and math.isfinite(saved_at),
    }
    if wrong := [name for name, valid in checks.items() if not valid]:
        raise ValueError(f"latest.json 형식 오류: {', '.join(wrong)}")
    return record


def _read_object(client: Any, shared: Shared, name: str, deadline: float) -> Iterator[bytes]:
    """객체 본문을 조각으로 읽기. 마감 시각을 넘으면 중단."""

    def check() -> None:
        if clock() > deadline:
            raise TimeoutError(f"공유 캐시 받기 {SHARED_SECONDS}초 초과")

    check()
    with closing(client.get_object(Bucket=shared.bucket, Key=name)["Body"]) as body:
        while True:
            check()
            chunk = body.read(CHUNK_BYTES)
            if not chunk:
                return
            yield chunk


def _fetch_latest(client: Any, shared: Shared, repo_name: str, deadline: float) -> dict[str, Any]:
    data = bytearray()
    for chunk in _read_object(client, shared, f"{_prefix(repo_name)}latest.json", deadline):
        data += chunk
        if len(data) > MAX_LATEST_BYTES:
            raise ValueError("latest.json 크기 초과")
    return _check_latest(json.loads(data), repo_name)


def _shared_stale_reason(shared: Shared, repo_name: str, key: str) -> str:
    """공유 캐시를 다시 만들어야 하는 이유. 판정 실패도 이유로 반환."""
    try:
        latest = _fetch_latest(_reader(shared), shared, repo_name, clock() + SHARED_SECONDS)
        return _record_stale_reason(latest, key)
    except Exception as exc:  # 공유 서버 문제로 작업을 실패시키지 않음
        _warn(f"공유 캐시 판정 실패, 갱신 진행: {_cause(exc)}")
        return f"공유 캐시 판정 실패: {_cause(exc)}"


def fresh(
    cache_root: Path,
    repo_name: str,
    repo: Path,
    screens: Any,
    image_id: str,
    *,
    shared: Shared | None = None,
) -> dict:
    """캐시 갱신 생략 가능 여부. 판정 실패는 갱신 필요. 공유 설정이 있으면 러너 캐시는 보지 않음."""
    key = ""
    try:
        key = input_key(repo, screens, image_id)
        if shared:
            reason = _shared_stale_reason(shared, repo_name, key)
        else:
            reason = _stale_reason(cache_root, repo_name, key)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        reason = f"판정 실패: {exc}"
        _warn(f"캐시 키 판정 실패, 갱신 진행: {str(exc)[:300]}")
    return {"fresh": not reason, "key": key, "reason": " ".join(reason.split())[:300]}


def _record_key(cache_root: Path, repo_name: str, key: str) -> None:
    """교체에 성공한 캐시의 키 기록. 키가 없으면 옛 키를 제거."""
    path = _key_path(cache_root, repo_name)
    try:
        if not key:
            path.unlink(missing_ok=True)
            return
        temp = path.with_name(f"{path.name}.tmp")
        temp.write_text(json.dumps({"key": key, "saved_at": now()}), encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        _warn(f"캐시 키 기록 실패, 다음 실행에서 다시 갱신: {str(exc)[:300]}")


def _temp_dir() -> tempfile.TemporaryDirectory[str]:
    """묶음 임시 폴더. 작업 폴더·러너 캐시 밖에 두고, 중단돼도 러너가 비우는 곳을 우선 사용."""
    parent = os.environ.get("RUNNER_TEMP") or None
    return tempfile.TemporaryDirectory(
        prefix="ue-screens-", dir=parent, ignore_cleanup_errors=True
    )


def _unpack(archive_path: Path, work: Path) -> None:
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("파이썬에 tarfile.data_filter 없음")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:") as archive:
        archive.extractall(work, filter="data")


def _restore_shared(
    shared: Shared, repo_name: str, work: Path, fresh_over: int
) -> dict[str, Any] | None:
    """공유 캐시를 작업 폴더에 풀기. 쓸 수 없으면 작업 폴더를 비우고 None."""
    deadline = clock() + SHARED_SECONDS
    try:
        client = _reader(shared)
        latest = _fetch_latest(client, shared, repo_name, deadline)
        if fresh_over and latest["bytes"] > fresh_over:
            size = latest["bytes"] / 1024**3
            _warn(f"공유 캐시 {size:.1f} GB 로 상한 초과, 빈 캐시에서 다시 시작")
            shutil.rmtree(work, ignore_errors=True)
            return {}
        with _temp_dir() as temp:
            archive_path = Path(temp) / "cache.tar"
            digest = hashlib.sha256()
            with archive_path.open("wb") as fh:
                for chunk in _read_object(client, shared, latest["object"], deadline):
                    digest.update(chunk)
                    fh.write(chunk)
            if digest.hexdigest() != latest["sha256"]:
                raise ValueError("묶음 SHA256 불일치")
            _unpack(archive_path, work)
        return {"hit": True, "bytes": _size(work), "source": "shared"}
    except Exception as exc:  # 공유 서버 문제로 PR 검사를 실패시키지 않음
        _warn(f"공유 캐시 사용 불가, 러너 캐시로 진행: {_cause(exc)}")
        shutil.rmtree(work, ignore_errors=True)
        return None


def _prune(client: Any, shared: Shared, repo_name: str, latest_object: str) -> None:
    """최신을 빼고 최근 순으로 SHARED_KEEP - 1 개만 남기고 옛 묶음 삭제. 실패는 경고."""
    try:
        listed = ue_artifacts._list_prefix_objects(client, shared.bucket, _prefix(repo_name))
        old = [
            item
            for item in listed
            if _is_archive(item["Key"], repo_name) and item["Key"] != latest_object
        ]
        old.sort(key=lambda item: item["LastModified"], reverse=True)
        targets = [{"Key": item["Key"]} for item in old[SHARED_KEEP - 1 :]]
        for start in range(0, len(targets), 1000):
            batch = {"Objects": targets[start : start + 1000]}
            response = client.delete_objects(Bucket=shared.bucket, Delete=batch)
            if errors := response.get("Errors"):
                raise OSError(f"{len(errors)}개 거부, 첫 오류 {errors[0].get('Code')}")
    except Exception as exc:  # 새 캐시는 이미 게시됨
        _warn(f"공유 캐시 옛 묶음 삭제 실패: {_cause(exc)}")


def publish(shared: Shared, repo_name: str, work: Path, *, key: str = "") -> dict[str, Any]:
    """작업 폴더를 묶어 올린 뒤 latest.json 교체. 도중에 실패하면 이전 latest.json 유지."""
    start = time.monotonic()
    run = os.environ.get("GITHUB_RUN_ID") or str(int(now()))
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT") or "1"
    client = _shared_client(shared)
    with _temp_dir() as temp:
        archive_path = Path(temp) / "cache.tar"
        with tarfile.open(archive_path, "w:") as archive:
            for child in sorted(work.iterdir()):
                archive.add(child, arcname=child.name)
        latest = {
            "object": f"{_prefix(repo_name)}{key or 'nokey'}-{run}-{attempt}.tar",
            "key": key,
            "sha256": ue_artifacts.sha256_file(archive_path),
            "bytes": _size(work),
            "saved_at": now(),
        }
        _check_latest(latest, repo_name)
        client.upload_file(
            str(archive_path),
            shared.bucket,
            latest["object"],
            Config=ue_artifacts._transfer_config(),
        )
    client.put_object(
        Bucket=shared.bucket,
        Key=f"{_prefix(repo_name)}latest.json",
        Body=json.dumps(latest).encode("ascii"),
        ContentType="application/json",
    )
    _prune(client, shared, repo_name, latest["object"])
    return {"object": latest["object"], "upload_seconds": round(time.monotonic() - start, 1)}


def restore(
    cache_root: Path,
    repo_name: str,
    work: Path,
    *,
    fresh_over: int = 0,
    shared: Shared | None = None,
) -> dict:
    """공유 캐시, 러너 캐시 순으로 작업 폴더에 복사. 원본은 읽기만 하고, 실패하면 빈 폴더로 계속."""
    current, _, previous = _paths(cache_root, repo_name)
    source = current if current.is_dir() else previous
    result = {"hit": False, "bytes": 0, "seconds": 0.0, "source": "none"}
    start = time.monotonic()
    found = _restore_shared(shared, repo_name, work, fresh_over) if shared else None
    try:
        if found is not None:
            result |= found
        elif source.is_dir():
            size = _size(source)
            if fresh_over and size > fresh_over:
                _warn(f"캐시 {size / 1024**3:.1f} GB 로 상한 초과, 빈 캐시에서 다시 시작")
            else:
                _copy(source, work)
                result |= {"hit": True, "bytes": size, "source": "local"}
    except OSError as exc:
        _warn(f"캐시 읽기 실패, 캐시 없이 촬영: {str(exc)[:300]}")
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    return result | {"seconds": round(time.monotonic() - start, 1)}


def save(cache_root: Path, repo_name: str, work: Path, *, key: str = "") -> dict:
    """작업 폴더를 .new 로 복사한 뒤 현재 캐시와 교체. 중단돼도 현재 또는 .prev 유지."""
    if not work.is_dir() or not any(work.iterdir()):
        raise OSError(f"캐시 저장 실패: {work} 비어 있음")
    current, new, previous = _paths(cache_root, repo_name)
    start = time.monotonic()
    current.parent.mkdir(parents=True, exist_ok=True)
    _copy(work, new)
    if current.exists():
        _remove(previous)
        current.rename(previous)
    try:
        new.rename(current)
    except OSError:
        if previous.exists() and not current.exists():
            previous.rename(current)
        raise
    _remove(previous)
    _record_key(cache_root, repo_name, key)
    return {"bytes": _size(current), "seconds": round(time.monotonic() - start, 1)}


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description=f"화면 촬영용 셰이더 캐시 복사·교체·갱신 판정 (<root>/{CACHE_NAME}/<저장소>)",
        epilog=(
            r"예: uv run --script scripts/ue_screens_cache.py restore --root D:\ue-cache "
            r"--repo-name my-game --work D:\work\ddc "
            "(종료 코드: 0 성공, 1 저장·업로드 실패, 2 사용법 오류. restore·fresh 는 실패해도 0). "
            f"공유 캐시 키는 환경 변수 {ACCESS_ENV}·{SECRET_ENV} 로만 받음"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("restore", "원본을 작업 폴더로 복사 (원본 변경 없음)"),
        ("save", "작업 폴더로 원본 교체 (기본 브랜치 전용)"),
        ("fresh", "셰이더 입력이 같고 7일 이내인지 판정 (캐시 변경 없음)"),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text)
        command.add_argument("--root", type=Path, required=True, help="러너 캐시 폴더")
        command.add_argument("--repo-name", required=True, help="저장소 이름")
        command.add_argument(
            "--endpoint", default="", help="공유 캐시 S3 주소 (비우면 러너 캐시만 사용)"
        )
        command.add_argument(
            "--bucket", default=SHARED_BUCKET, help=f"공유 캐시 버킷 (기본 {SHARED_BUCKET})"
        )
        if name == "fresh":
            command.add_argument("--repo", type=Path, required=True, help="대상 저장소 경로")
            command.add_argument("--config-env", required=True, help="설정 JSON 환경 변수 이름")
            command.add_argument("--image-id", required=True, help="컨테이너 이미지 ID")
            command.add_argument("--github-output", type=Path, help="fresh·key 를 쓸 파일")
            continue
        command.add_argument("--work", type=Path, required=True, help="작업 폴더")
        if name == "save":
            command.add_argument("--key", default="", help="fresh 가 낸 키 (교체 성공 뒤 기록)")
        if name == "restore":
            command.add_argument(
                "--fresh-if-large", action="store_true", help="상한을 넘은 캐시는 복사하지 않음"
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not REPO_NAME_RE.fullmatch(args.repo_name):
        parser.error(f"--repo-name 형식 오류: {args.repo_name!r}")
    shared = _shared_config(args.endpoint, args.bucket)
    if args.command == "fresh":
        try:
            screens = json.loads(os.environ[args.config_env]).get("screens")
        except (KeyError, ValueError, AttributeError) as exc:
            parser.error(f"--config-env 조회 실패: {exc!r}")
        result = fresh(
            args.root, args.repo_name, args.repo, screens, args.image_id, shared=shared
        )
        if args.github_output is not None:
            with args.github_output.open("a", encoding="utf-8") as fh:
                fh.write(f"fresh={str(result['fresh']).lower()}\nkey={result['key']}\n")
    elif args.command == "restore":
        fresh_over = MAX_CACHE_BYTES if args.fresh_if_large else 0
        result = restore(
            args.root, args.repo_name, args.work, fresh_over=fresh_over, shared=shared
        )
    else:
        try:
            result = save(args.root, args.repo_name, args.work, key=args.key)
        except OSError as exc:
            _annotate("error", f"캐시 저장 실패: {exc}")
            return 1
        if shared:
            try:
                result |= publish(shared, args.repo_name, args.work, key=args.key)
            except Exception as exc:  # 다른 러너가 옛 캐시를 쓰게 되므로 작업 실패로 표시
                _annotate("error", f"공유 캐시 업로드 실패: {_cause(exc)}")
                return 1
    # fresh 는 PowerShell 이 파싱. 콘솔 코드 페이지와 무관하게 ASCII 출력
    print(json.dumps(result, ensure_ascii=args.command == "fresh"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
