#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""화면 촬영용 셰이더 캐시의 복사(restore)·원본 교체(save)·갱신 필요 판정(fresh) CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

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

sleep = time.sleep
now = time.time


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _warn(message: str) -> None:
    line = " ".join(message.split()).replace("%", "%25")
    print(f"::warning title=ue_screens_cache::{line}", file=sys.stderr)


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
    record = json.loads(path.read_text(encoding="utf-8"))
    if record["key"] != key:
        return "셰이더 입력 변경"
    age = now() - float(record["saved_at"])
    if not 0 <= age <= MAX_KEY_AGE_SECONDS:
        return f"저장 뒤 {age / 86400:.1f}일 경과"
    return ""


def fresh(cache_root: Path, repo_name: str, repo: Path, screens: Any, image_id: str) -> dict:
    """캐시 갱신 생략 가능 여부. 판정 실패는 갱신 필요."""
    key = ""
    try:
        key = input_key(repo, screens, image_id)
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


def restore(cache_root: Path, repo_name: str, work: Path, *, fresh_over: int = 0) -> dict:
    """원본을 읽기만 해 작업 폴더로 복사. 실패하면 빈 폴더로 계속."""
    current, _, previous = _paths(cache_root, repo_name)
    source = current if current.is_dir() else previous
    result = {"hit": False, "bytes": 0, "seconds": 0.0}
    start = time.monotonic()
    try:
        if source.is_dir():
            size = _size(source)
            if fresh_over and size > fresh_over:
                _warn(f"캐시 {size / 1024**3:.1f} GB 로 상한 초과, 빈 캐시에서 다시 시작")
            else:
                _copy(source, work)
                result |= {"hit": True, "bytes": size}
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
            "(종료 코드: 0 성공, 1 저장 실패, 2 사용법 오류. restore·fresh 는 실패해도 0)"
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
    if args.command == "fresh":
        try:
            screens = json.loads(os.environ[args.config_env]).get("screens")
        except (KeyError, ValueError, AttributeError) as exc:
            parser.error(f"--config-env 조회 실패: {exc!r}")
        result = fresh(args.root, args.repo_name, args.repo, screens, args.image_id)
        if args.github_output is not None:
            with args.github_output.open("a", encoding="utf-8") as fh:
                fh.write(f"fresh={str(result['fresh']).lower()}\nkey={result['key']}\n")
    elif args.command == "restore":
        fresh_over = MAX_CACHE_BYTES if args.fresh_if_large else 0
        result = restore(args.root, args.repo_name, args.work, fresh_over=fresh_over)
    else:
        try:
            result = save(args.root, args.repo_name, args.work, key=args.key)
        except OSError as exc:
            print(f"::error title=ue_screens_cache::캐시 저장 실패: {exc}", file=sys.stderr)
            return 1
    # fresh 는 PowerShell 이 파싱. 콘솔 코드 페이지와 무관하게 ASCII 출력
    print(json.dumps(result, ensure_ascii=args.command == "fresh"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
