#!/usr/bin/env python3
"""PR 의 언리얼 검사 생략(문서·파이썬만 변경) 판정 CLI. 판정이 애매하면 전체 검사."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# 검사 범위를 정하는 설정. 문서 목록과 무관하게 전체 검사
CONFIG_PATH = ".github/config/ue.toml"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def glob_regex(pattern: str) -> re.Pattern[str]:
    """`**`(0개 이상 폴더)·`*`(`/` 제외)만 해석하는 글롭. 나머지 문자는 그대로 비교."""
    parts = pattern.split("/")
    regex = ""
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part == "**":
            regex += r"[^/]+(?:/[^/]+)*" if last else r"(?:[^/]+/)*"
        else:
            regex += "[^/]*".join(map(re.escape, re.split(r"\*+", part)))
            regex += "" if last else "/"
    return re.compile(regex)


def changed_files(repo: Path, base: str) -> list[str]:
    """base 와 병합된 HEAD 사이에서 바뀐 경로. 이름 변경은 삭제와 추가로 분리."""
    command = ["git", "-C", str(repo), "diff", "--name-only", "-z", "--no-renames"]
    # 서브모듈 ignore 설정이 있어도 포인터 변경 포함
    command += ["--ignore-submodules=none", base, "HEAD", "--"]
    done = subprocess.run(
        command, check=True, capture_output=True, timeout=120, creationflags=CREATE_NO_WINDOW
    )
    return [name.decode("utf-8", "surrogateescape") for name in done.stdout.split(b"\0") if name]


def _is_screen_input(path: str, screens: dict[str, Any]) -> bool:
    # 대소문자만 다른 경로는 Windows 에서 같은 폴더
    name = path.casefold()
    baseline = screens["baseline"].casefold()
    return name == screens["titles"].casefold() or f"{name}/".startswith(f"{baseline}/")


def full_reason(files: list[str], config: dict[str, Any], *, python_only: bool = False) -> str:
    """전체 검사가 필요한 이유. 문서만(python_only 면 파이썬 도구 포함) 바뀌었으면 빈 문자열."""
    if not files:
        return "바뀐 파일 없음"
    allowed = list(config["changes_docs"])
    if python_only:
        allowed += config.get("changes_python_only", [])
    patterns = [glob_regex(pattern) for pattern in allowed]
    # 안전 목록이라 대소문자 무시
    inputs = [
        re.compile(glob_regex(pattern).pattern, re.IGNORECASE)
        for pattern in config.get("changes_unreal_inputs", [])
    ]
    screens = config.get("screens")
    for path in files:
        if any(pattern.fullmatch(path) for pattern in inputs):
            return f"언리얼 검사 입력 변경: {path!r}"
        if path.casefold() == CONFIG_PATH:
            return f"검사 설정 변경: {path!r}"
        if screens and _is_screen_input(path, screens):
            return f"기준 화면 변경: {path!r}"
        if not any(pattern.fullmatch(path) for pattern in patterns):
            return f"문서 목록 밖 변경: {path!r}"
    return ""


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="PR 의 언리얼 검사 생략 여부 판정",
        epilog="예: python3 ue_changes.py --repo app --config-env CONFIG_JSON --base <sha> "
        "--pr-number 7 --github-output $GITHUB_OUTPUT (종료 코드: 0 판정, 1 실패, 2 사용법 오류)",
    )
    parser.add_argument("--repo", type=Path, required=True, help="병합된 대상 저장소 경로")
    parser.add_argument("--config-env", required=True, help="설정 JSON 을 담은 환경 변수 이름")
    parser.add_argument("--base", required=True, help="비교 기준 커밋 sha")
    parser.add_argument("--github-output", type=Path, required=True, help="docs_only·unreal_skip 을 쓸 파일")
    parser.add_argument("--pr-number", default="", help="PR 번호 (빈 값이면 전체 검사)")
    parser.add_argument("--force-full", action="store_true", help="항상 전체 검사")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        config = json.loads(os.environ[args.config_env])
        files: list[str] = []
        if not args.pr_number:
            reason = "PR 번호 없음"
        elif args.force_full:
            reason = "전체 검사 지정"
        elif not config.get("changes_docs"):
            reason = "[changes] docs 설정 없음"
        else:
            files = changed_files(args.repo, args.base)
            reason = full_reason(files, config)
        unreal_skip = not reason
        # 파이썬 테스트가 없으면 아무 검사 없이 병합되므로 생략하지 않음
        if files and reason and config.get("changes_python_only") and config.get("python_tests"):
            unreal_skip = not full_reason(files, config, python_only=True)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", "replace").strip()
        print(f"::error title=ue_changes::변경 목록 조회 실패: {detail}", file=sys.stderr)
        return 1
    except (OSError, KeyError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"::error title=ue_changes::변경 분류 실패: {exc!r}", file=sys.stderr)
        return 1

    results = [
        f"docs_only={'false' if reason else 'true'}",
        f"unreal_skip={'true' if unreal_skip else 'false'}",
    ]
    with args.github_output.open("a", encoding="utf-8") as fh:
        fh.write("".join(f"{line}\n" for line in results))
    why = "문서만 변경" if not reason else "문서·파이썬만 변경" if unreal_skip else reason
    print(f"{' '.join(results)} ({why})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
