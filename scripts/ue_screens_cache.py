#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""화면 촬영용 셰이더 캐시를 작업 폴더로 복사(restore)·원본 교체(save)하는 CLI."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path

CACHE_NAME = "screens-ddc"
REPO_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
COPY_ATTEMPTS = 3
RETRY_SECONDS = 5.0
MAX_CACHE_BYTES = 20 * 1024**3  # 넘으면 다음 저장 때 빈 캐시에서 다시 시작

sleep = time.sleep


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


def save(cache_root: Path, repo_name: str, work: Path) -> dict:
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
    return {"bytes": _size(current), "seconds": round(time.monotonic() - start, 1)}


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description=f"화면 촬영용 셰이더 캐시 복사·교체 (<root>/{CACHE_NAME}/<저장소>)",
        epilog=(
            r"예: uv run --script scripts/ue_screens_cache.py restore --root D:\ue-cache "
            r"--repo-name my-game --work D:\work\ddc "
            "(종료 코드: 0 성공, 1 저장 실패, 2 사용법 오류. restore 는 실패해도 0)"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("restore", "원본을 작업 폴더로 복사 (원본 변경 없음)"),
        ("save", "작업 폴더로 원본 교체 (기본 브랜치 전용)"),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text)
        command.add_argument("--root", type=Path, required=True, help="러너 캐시 폴더")
        command.add_argument("--repo-name", required=True, help="저장소 이름")
        command.add_argument("--work", type=Path, required=True, help="작업 폴더")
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
    if args.command == "restore":
        fresh_over = MAX_CACHE_BYTES if args.fresh_if_large else 0
        result = restore(args.root, args.repo_name, args.work, fresh_over=fresh_over)
    else:
        try:
            result = save(args.root, args.repo_name, args.work)
        except OSError as exc:
            print(f"::error title=ue_screens_cache::캐시 저장 실패: {exc}", file=sys.stderr)
            return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
