#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""PR 검사 통과 조합(head·base·공용 워크플로)의 커밋 상태 기록·조회 CLI. 초안 해제 뒤 재검사 생략 판정."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ue_test_proof import REPO_RE, SHA_RE, URL_RE, _matching, _utf8_streams

CONTEXT = "ci-verified"
# 상태를 쓴 주체가 워크플로 토큰인 기록만 인정
CREATOR = "github-actions[bot]"
# 같은 태그의 엔진 이미지·저장소 변수 교체 대비
MAX_AGE = timedelta(days=7)
TIMEOUT_SECONDS = 15
DESCRIPTION_RE = re.compile(r"base=([0-9a-f]{40,64}) wf=([0-9a-f]{40,64})")
# pr-merge 가 검사 실패 때 남기는 merge-queue 설명. cancelled 는 초안 해제의 실행 취소로도 남아 제외
FAILED_RE = re.compile(r"failed base=([0-9a-f]{7,64})\b")

Opener = Callable[..., Any]


def _warn(message: str) -> None:
    print(f"::warning title=ue_pr_pass::{message}", file=sys.stderr)


def _request(opener: Opener, path: str, body: dict[str, str] | None = None) -> Any:
    """GitHub API 호출. 토큰은 환경 변수로만 전달."""
    api = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(f"{api}{path}", data=data, headers=headers)
    with opener(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(response.read())


def find_pass(
    statuses: list[dict[str, Any]], base: str, workflow_sha: str, now: datetime
) -> tuple[str | None, str]:
    """최신순 커밋 상태에서 재사용할 통과 실행 주소 판정. (주소 또는 None, 사유)."""
    index = next((i for i, s in enumerate(statuses) if s.get("context") == CONTEXT), None)
    if index is None:
        return None, "통과 기록 없음"
    latest = statuses[index]
    if latest.get("state") != "success":
        return None, "최신 기록이 성공 아님"
    if (latest.get("creator") or {}).get("login") != CREATOR:
        return None, "기록 작성자 불일치"
    match = DESCRIPTION_RE.fullmatch(latest.get("description") or "")
    if match is None:
        return None, "기록 형식 불일치"
    if match[1] != base:
        return None, "기준 브랜치 변경"
    if match[2] != workflow_sha:
        return None, "공용 워크플로 변경"
    created = datetime.fromisoformat(latest.get("created_at") or "")
    if now - created > MAX_AGE:
        return None, "기록 만료"
    # 목록 앞쪽이 기록 이후에 생긴 상태
    for status in statuses[:index]:
        if status.get("context") != "merge-queue" or status.get("state") not in (
            "failure",
            "error",
        ):
            continue
        failed = FAILED_RE.match(status.get("description") or "")
        if failed and base.startswith(failed[1]):
            return None, "기록 이후 검사 실패"
    url = latest.get("target_url") or ""
    if not URL_RE.fullmatch(url):
        return None, "실행 주소 형식 불일치"
    return url, "같은 조합 통과"


def _check(args: argparse.Namespace, opener: Opener, now: datetime) -> dict[str, object]:
    url, reason = None, "강제 검사"
    if args.force != "true":
        try:
            statuses = _request(
                opener, f"/repos/{args.repo}/commits/{args.head}/statuses?per_page=100"
            )
            if not isinstance(statuses, list) or not all(isinstance(s, dict) for s in statuses):
                raise ValueError("상태 목록 아님")
            url, reason = find_pass(statuses, args.base, args.workflow_sha, now)
        # 조회·형식 문제는 전체 검사로 진행
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            TypeError,
            AttributeError,
        ) as exc:
            reason = "조회 실패"
            _warn(f"통과 기록 조회 실패(전체 검사 진행): {exc}")
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"hit={'true' if url else 'false'}\nrun_url={url or ''}\n")
    if url and args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(
                f"### PR 검사 생략\n\n같은 조합(head·main·워크플로)이 [이전 검사]({url})에서 통과\n"
            )
    return {"hit": url is not None, "run_url": url, "reason": reason}


def _record(args: argparse.Namespace, opener: Opener) -> dict[str, object]:
    body = {
        "state": "success",
        "context": CONTEXT,
        "description": f"base={args.base} wf={args.workflow_sha}",
        "target_url": args.run_url,
    }
    try:
        _request(opener, f"/repos/{args.repo}/statuses/{args.head}", body)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        _warn(f"통과 기록 저장 실패(검사 결과에는 영향 없음): {exc}")
        return {"recorded": False}
    return {"recorded": True}


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--repo",
        type=_matching(REPO_RE, "<소유자>/<저장소>"),
        required=True,
        help="대상 저장소",
    )
    sha = _matching(SHA_RE, "git 커밋 해시")
    common.add_argument("--head", type=sha, required=True, help="PR HEAD 커밋")
    common.add_argument("--base", type=sha, required=True, help="기준 브랜치 커밋")
    common.add_argument("--workflow-sha", type=sha, required=True, help="공용 워크플로 커밋")

    parser = argparse.ArgumentParser(
        description="PR 검사 통과 조합의 커밋 상태 기록·조회 CLI (토큰: GH_TOKEN 또는 GITHUB_TOKEN)",
        epilog=(
            "예: python3 scripts/ue_pr_pass.py check --repo E4-Unreal/project-test --head <sha> "
            "--base <sha> --workflow-sha <sha> (종료 코드: 0 성공·API 실패 경고, 2 사용법 오류)"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", parents=[common], help="통과 기록 조회")
    check.add_argument(
        "--force",
        choices=("true", "false"),
        default="false",
        help="true면 조회 없이 전체 검사",
    )
    check.add_argument("--github-output", type=Path, help="GITHUB_OUTPUT 파일 (hit·run_url 기록)")
    check.add_argument("--summary", type=Path, help="GITHUB_STEP_SUMMARY 파일 (재사용할 때만)")
    record = sub.add_parser("record", parents=[common], help="통과 기록 저장")
    record.add_argument(
        "--run-url",
        type=_matching(URL_RE, "https:// 주소"),
        required=True,
        help="통과한 실행 주소",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    opener: Opener = urllib.request.urlopen,
    now: datetime | None = None,
) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    if args.command == "check":
        result = _check(args, opener, now or datetime.now(UTC))
    else:
        result = _record(args, opener)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
