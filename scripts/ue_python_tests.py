#!/usr/bin/env python3
"""ue.toml `[python] tests` 명령 실행 CLI. 셸 없이 차례로 모두 실행."""

from __future__ import annotations

import argparse
import codecs
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NOT_STARTED = 127


def _utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def run_command(command: str, cwd: Path) -> int:
    """명령 하나를 실행하며 출력을 바로 전달. 시작하지 못하면 127."""
    try:
        argv = shlex.split(command)
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, ValueError) as exc:
        print(f"::error title=ue_python_tests::명령 시작 실패: {exc}", flush=True)
        return NOT_STARTED
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with process:
        while chunk := process.stdout.read1(65536):
            print(decoder.decode(chunk), end="", flush=True)
    print(decoder.decode(b"", final=True), flush=True)
    return process.returncode


def write_summary(path: Path, rows: list[tuple[str, int, float]]) -> None:
    """명령별 종료 코드·걸린 시간 표 추가."""
    lines = ["### Python 테스트", "", "| 명령 | 종료 코드 | 시간 (s) |", "|---|---|---|"]
    for command, code, seconds in rows:
        cell = " ".join(command.split()).replace("|", "\\|")
        lines.append(f"| `{cell}` | {code} | {seconds:.1f} |")
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="ue.toml [python] tests 명령 실행",
        epilog="예: python3 ue_python_tests.py --config-env CONFIG_JSON --cwd app "
        "--summary $GITHUB_STEP_SUMMARY (종료 코드: 0 모두 성공, 1 실패, 2 사용법 오류)",
    )
    parser.add_argument("--config-env", required=True, help="설정 JSON 을 담은 환경 변수 이름")
    parser.add_argument("--cwd", type=Path, default=Path("."), help="명령을 실행할 폴더")
    parser.add_argument("--summary", type=Path, default=None, help="결과 표를 덧붙일 파일")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    commands = json.loads(os.environ.get(args.config_env) or "{}").get("python_tests")
    if not commands:
        print("::error title=ue_python_tests::실행할 [python] tests 명령 없음", file=sys.stderr)
        return 1

    rows: list[tuple[str, int, float]] = []
    for command in commands:
        print(f"::group::{' '.join(command.split())}", flush=True)
        started = time.monotonic()
        code = run_command(command, args.cwd)
        rows.append((command, code, time.monotonic() - started))
        print("::endgroup::", flush=True)
        if code:
            print(f"::error title=ue_python_tests::명령 실패 (종료 코드 {code})", flush=True)
    if args.summary is not None:
        write_summary(args.summary, rows)
    return 1 if any(code for _, code, _ in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
