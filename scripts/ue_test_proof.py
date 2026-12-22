#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""PR 테스트 통과 기록 저장·조회 CLI. 같은 입력을 배포에서 다시 테스트하지 않기 위한 판정."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

PLATFORMS = ("Linux", "Win64")
MAX_AGE_SECONDS = 30 * 24 * 3600
REPO_RE = re.compile(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9._-]+")
SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Step Summary 마크다운을 깨는 문자 제외
URL_RE = re.compile(r"https://[^\s<>()\[\]|`]+")


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _warn(message: str) -> None:
    print(f"::warning title=ue_test_proof::{message}", file=sys.stderr)


def proof_key(platform: str, tree: str, image_id: str, test_filter: str, workflow_sha: str) -> str:
    """테스트 결과를 정하는 입력 전체의 해시. JSON 배열로 필드 경계 구분."""
    fields = [platform, tree, image_id, test_filter, workflow_sha]
    return hashlib.sha256(json.dumps(fields).encode("utf-8")).hexdigest()


def read_proof(path: Path, now: float) -> str | None:
    """유효한 기록의 실행 주소. 없음·만료·손상·읽기 실패는 None."""
    try:
        if now - path.stat().st_mtime > MAX_AGE_SECONDS:
            return None
        url = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        _warn(f"통과 기록 읽기 실패: {exc}")
        return None
    return url if URL_RE.fullmatch(url) else None


def write_proof(path: Path, run_url: str) -> None:
    """임시 파일을 거친 원자적 기록."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(f"{run_url}\n")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def remove_expired(folder: Path, now: float) -> int:
    """폴더 바로 아래 만료 파일 삭제 수."""
    removed = 0
    for entry in folder.iterdir():
        if entry.is_file() and now - entry.stat().st_mtime > MAX_AGE_SECONDS:
            entry.unlink(missing_ok=True)
            removed += 1
    return removed


def _check(args: argparse.Namespace, path: Path) -> dict[str, object]:
    url = None if args.clean_cache == "true" else read_proof(path, time.time())
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"hit={'true' if url else 'false'}\nrun_url={url or ''}\n")
    if url and args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(
                f"### {args.platform} 자동화 테스트 생략\n\n같은 내용이 [PR 검사]({url})에서 통과\n"
            )
    return {"hit": url is not None, "run_url": url, "key": path.name}


def _record(args: argparse.Namespace, path: Path) -> dict[str, object]:
    recorded, removed = False, 0
    try:
        # 캐시 디스크가 붙지 않은 러너에 폴더를 새로 만들지 않기 위한 확인
        if not args.root.is_dir():
            raise FileNotFoundError(f"캐시 루트 없음 ({args.root})")
        write_proof(path, args.run_url)
        recorded = True
        removed = remove_expired(path.parent, time.time())
    except OSError as exc:
        _warn(f"통과 기록 처리 실패(테스트 결과에는 영향 없음): {exc}")
    return {"recorded": recorded, "removed": removed, "key": path.name}


def _matching(pattern: re.Pattern[str], expected: str):
    def parse(value: str) -> str:
        if not pattern.fullmatch(value):
            raise argparse.ArgumentTypeError(f"{expected} 필요 ({value!r})")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", type=Path, required=True, help="러너 로컬 캐시 루트")
    common.add_argument(
        "--repo",
        type=_matching(REPO_RE, "<소유자>/<저장소>"),
        required=True,
        help="대상 저장소",
    )
    common.add_argument("--platform", choices=PLATFORMS, required=True, help="테스트 플랫폼")
    common.add_argument(
        "--tree",
        type=_matching(SHA_RE, "git 트리 해시"),
        required=True,
        help="테스트한 git 트리",
    )
    common.add_argument(
        "--image-id",
        type=_matching(re.compile(r"\S+"), "이미지 ID"),
        required=True,
        help="UE 컨테이너 이미지 ID",
    )
    common.add_argument("--test-filter", required=True, help="Automation RunTests 필터")
    common.add_argument(
        "--workflow-sha",
        type=_matching(SHA_RE, "git 커밋 해시"),
        required=True,
        help="공용 워크플로 커밋",
    )

    parser = argparse.ArgumentParser(
        description="PR 테스트 통과 기록 저장·조회 CLI",
        epilog=(
            "예: python3 scripts/ue_test_proof.py check --root /ue-ddc --repo E4-Unreal/project-test "
            "--platform Linux --tree <sha> --image-id sha256:<id> --test-filter MyGame. "
            "--workflow-sha <sha> (종료 코드: 0 성공·기록 실패 경고, 2 사용법 오류)"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", parents=[common], help="통과 기록 조회")
    check.add_argument(
        "--clean-cache",
        choices=("true", "false"),
        default="false",
        help="true면 기록 무시",
    )
    check.add_argument("--github-output", type=Path, help="GITHUB_OUTPUT 파일 (hit·run_url 기록)")
    check.add_argument("--summary", type=Path, help="GITHUB_STEP_SUMMARY 파일 (기록이 있을 때만)")
    record = sub.add_parser("record", parents=[common], help="통과 기록 저장 및 만료분 삭제")
    record.add_argument(
        "--run-url",
        type=_matching(URL_RE, "https:// 주소"),
        required=True,
        help="통과한 실행 주소",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    key = proof_key(args.platform, args.tree, args.image_id, args.test_filter, args.workflow_sha)
    path = args.root / "proof" / args.repo / key
    result = _check(args, path) if args.command == "check" else _record(args, path)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
