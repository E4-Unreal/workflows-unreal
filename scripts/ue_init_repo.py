#!/usr/bin/env python3
"""새 언리얼 프로젝트에 공용 UE CI/CD 워크플로·설정 파일을 도입하는 CLI."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

REQUIRED_VARIABLES = ["UE_REGISTRY", "ARTIFACTS_ENDPOINT"]
OPTIONAL_VARIABLES = ["ARTIFACTS_CONSOLE_URL"]  # 비공개 버킷이면 릴리스 링크에 필요
REQUIRED_SECRETS = [
    "UE_REGISTRY_USER",
    "UE_REGISTRY_TOKEN",
    "ARTIFACTS_ACCESS_KEY",
    "ARTIFACTS_SECRET_KEY",
]
OPTIONAL_SECRETS = [
    "DIST_APP_ID",
    "DIST_APP_PRIVATE_KEY",
    "SUBMODULES_TOKEN",
    # ue.toml [dvc] 를 켠 저장소의 에셋 읽기 키: pr.yml, release.yml
    "DVC_ACCESS_KEY",
    "DVC_SECRET_KEY",
    # 공유 화면 캐시: READ 는 pr.yml, WRITE 는 screens-cache.yml
    "UE_CACHE_READ_ACCESS_KEY",
    "UE_CACHE_READ_SECRET_KEY",
    "UE_CACHE_WRITE_ACCESS_KEY",
    "UE_CACHE_WRITE_SECRET_KEY",
]

PR_YML = """name: pr

on:
  pull_request:
    types: [opened, reopened, synchronize, edited, ready_for_review]
  workflow_dispatch:
    inputs:
      pr:
        description: 검사·자동 병합할 PR 번호 (빈 값이면 브랜치 검사만 실행)
        required: false
        type: string
        default: ''
      attempt:
        description: main 변경 시 재검사 시도 횟수
        required: false
        type: string
        default: '0'
      run_windows_test:
        description: true면 Win64 자동화 테스트 추가 실행
        required: false
        type: boolean
        default: false
      clean_cache:
        description: true면 UBT 증분 캐시 없이 클린 빌드
        required: false
        type: boolean
        default: false

permissions: {}

concurrency:
  group: >-
    ${{ github.event_name == 'pull_request' && github.event.action == 'edited' && github.event.changes.title == null
        && format('pr-noop-{0}-{1}', github.event.pull_request.number, github.run_id)
        || format('pr-{0}', github.event_name == 'pull_request' && github.event.pull_request.number || inputs.pr || github.ref) }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

jobs:
  ci:
    if: ${{ !(github.event_name == 'pull_request' && github.event.action == 'edited' && github.event.changes.title == null) }}
    uses: E4-Unreal/workflows-unreal/.github/workflows/ue-ci.yml@v1
    permissions:
      contents: write # App 토큰 미설정 시 fallback squash 병합
      pull-requests: write # PR 조회·병합
      issues: write # 충돌·재검사 안내 댓글
      statuses: write # merge-queue 상태 기록
      actions: write # main 변경 시 재검사 workflow_dispatch
    with:
      pr_number: ${{ github.event.pull_request.number || inputs.pr }}
      attempt: ${{ inputs.attempt || '0' }}
      dispatch_workflow: pr.yml
      run_windows_test: ${{ github.event_name == 'workflow_dispatch' && inputs.run_windows_test }}
      clean_cache: ${{ github.event_name == 'workflow_dispatch' && inputs.clean_cache }}
      registry: ${{ vars.UE_REGISTRY }}
      artifacts_endpoint: ${{ vars.ARTIFACTS_ENDPOINT }}
      workflows_ref: v1
    secrets:
      UE_REGISTRY_USER: ${{ secrets.UE_REGISTRY_USER }}
      UE_REGISTRY_TOKEN: ${{ secrets.UE_REGISTRY_TOKEN }}
      DIST_APP_ID: ${{ secrets.DIST_APP_ID }}
      DIST_APP_PRIVATE_KEY: ${{ secrets.DIST_APP_PRIVATE_KEY }}
      SUBMODULES_TOKEN: ${{ secrets.SUBMODULES_TOKEN }}
      UE_CACHE_ACCESS_KEY: ${{ secrets.UE_CACHE_READ_ACCESS_KEY }}
      UE_CACHE_SECRET_KEY: ${{ secrets.UE_CACHE_READ_SECRET_KEY }}
      DVC_ACCESS_KEY: ${{ secrets.DVC_ACCESS_KEY }}
      DVC_SECRET_KEY: ${{ secrets.DVC_SECRET_KEY }}
"""

RELEASE_YML = """name: release
run-name: ${{ github.event_name == 'workflow_dispatch' && inputs.dry_run && 'release (dry run)' || '' }}

on:
  push:
    branches: [main]
    tags:
      - 'v*.*.*'
      - '!v*.dev*'
  workflow_dispatch:
    inputs:
      dry_run:
        description: true면 아무것도 올리지 않고 다음 판만 확인
        required: false
        type: boolean
        default: true
      clean_cache:
        description: true면 UBT 증분 캐시 없이 클린 빌드
        required: false
        type: boolean
        default: false

permissions:
  contents: read

jobs:
  release:
    uses: E4-Unreal/workflows-unreal/.github/workflows/ue-release.yml@v1
    permissions:
      contents: write # 태그·Release 생성 및 개발판 정리
      pull-requests: read # 릴리즈 노트용 PR 본문 조회
    with:
      dry_run: ${{ github.event_name == 'workflow_dispatch' && inputs.dry_run }}
      clean_cache: ${{ github.event_name == 'workflow_dispatch' && inputs.clean_cache }}
      registry: ${{ vars.UE_REGISTRY }}
      artifacts_endpoint: ${{ vars.ARTIFACTS_ENDPOINT }}
      artifacts_console_url: ${{ vars.ARTIFACTS_CONSOLE_URL }}
      workflows_ref: v1
    secrets:
      UE_REGISTRY_USER: ${{ secrets.UE_REGISTRY_USER }}
      UE_REGISTRY_TOKEN: ${{ secrets.UE_REGISTRY_TOKEN }}
      ARTIFACTS_ACCESS_KEY: ${{ secrets.ARTIFACTS_ACCESS_KEY }}
      ARTIFACTS_SECRET_KEY: ${{ secrets.ARTIFACTS_SECRET_KEY }}
      SUBMODULES_TOKEN: ${{ secrets.SUBMODULES_TOKEN }}
      DVC_ACCESS_KEY: ${{ secrets.DVC_ACCESS_KEY }}
      DVC_SECRET_KEY: ${{ secrets.DVC_SECRET_KEY }}
"""

PRUNE_YML = """name: prune

on:
  workflow_dispatch:
    inputs:
      keep:
        description: 유지할 최신 개발판 개수 (비우면 ue.toml keep_dev 사용)
        required: false
        type: string
        default: ''
      dry_run:
        description: true면 삭제하지 않고 대상 목록만 출력
        required: false
        type: boolean
        default: true

permissions:
  contents: read

jobs:
  prune:
    uses: E4-Unreal/workflows-unreal/.github/workflows/ue-prune-dev.yml@v1
    permissions:
      contents: write # 오래된 개발판 Release·태그 삭제
    with:
      keep: ${{ inputs.keep }}
      dry_run: ${{ inputs.dry_run }}
      artifacts_endpoint: ${{ vars.ARTIFACTS_ENDPOINT }}
      workflows_ref: v1
    secrets:
      ARTIFACTS_ACCESS_KEY: ${{ secrets.ARTIFACTS_ACCESS_KEY }}
      ARTIFACTS_SECRET_KEY: ${{ secrets.ARTIFACTS_SECRET_KEY }}
"""

PR_TEMPLATE_MD = """## 왜

## 릴리즈 노트

<!--
사용자가 알아볼 말로 한 줄씩. 분류는 추가·개선·수정·제거. 릴리즈 페이지에 그대로 표시.
절을 비우면 PR 제목으로 대체.
- 추가: 기기를 골라도 목록이 남고 상세가 옆에 나란히 보임
- 수정: 버튼 그림이 가끔 크게 나오던 문제
-->

## 화면 비교

<!--
화면이 뚜렷하게 바뀐 PR 만. 같은 조건의 전체 화면을 docs/ui/changes/<주제>/ 에 커밋.
**무엇이 달라졌는지**

| 이전 | 이후 |
|---|---|
| ![이전](https://github.com/<저장소>/blob/<PR 커밋 sha>/docs/ui/changes/<주제>/<장면>_before.jpg?raw=true) | ![이후](https://github.com/<저장소>/blob/<PR 커밋 sha>/docs/ui/changes/<주제>/<장면>_after.jpg?raw=true) |

<sub>같은 조건: 공간, 해상도, 언어, 예열 시간, 장면</sub>
-->

## 검증
"""

ACTIONLINT_YML = """self-hosted-runner:
  labels:
    - arc-linux-low
    - arc-linux-xlarge
    - vm-windows-xlarge
"""


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _default_gh_runner(args: list[str]) -> str:
    proc = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return proc.stdout


def render_ue_toml(
    uproject: str,
    *,
    test_filter: str = "",
    run_tests: bool = True,
    lfs: bool = True,
) -> str:
    """새 프로젝트용 .github/config/ue.toml 본문 생성."""
    norm = uproject.strip().replace("\\", "/")
    if not norm.endswith(".uproject"):
        raise ValueError(f"uproject 확장자 오류: .uproject 필요 ({norm})")
    proj_name = Path(norm).stem
    eff_filter = test_filter.strip() or f"{proj_name}."
    run_tests_str = "true" if run_tests else "false"
    lfs_str = "true" if lfs else "false"
    return (
        f'uproject = "{norm}"\n'
        f'test_filter = "{eff_filter}"\n'
        f"lfs = {lfs_str}\n"
        "\n"
        "[ci]\n"
        'targets = ["Linux"]\n'
        f"run_tests = {run_tests_str}\n"
        "\n"
        "[release]\n"
        'targets = ["Win64", "Linux"]\n'
        'configuration = "Shipping"\n'
        "keep_dev = 5\n"
        'artifacts_bucket = "unreal"\n'
        f"run_tests = {run_tests_str}\n"
        "\n"
        "[engine]\n"
        'linux_variant = "dev-slim"\n'
        'windows_variant = "dev-minimal"\n'
        "\n"
        "[cache]\n"
        "enabled = true\n"
        "ddc = true\n"
        "ubt = true\n"
        'windows_cache_root = "D:\\\\ue-cache"\n'
        "\n"
        "[runners]\n"
        'light = "arc-linux-low"\n'
        'linux = "arc-linux-xlarge"\n'
        'windows = "vm-windows-xlarge"\n'
        "\n"
        "# 큰 에셋을 DVC 로 둘 때만 켬 (시크릿 DVC_ACCESS_KEY, DVC_SECRET_KEY 필요)\n"
        "# [dvc]\n"
        "# enabled = true\n"
        f'# targets = ["{proj_name}/Content"]\n'
    )


def build_files(
    uproject: str,
    *,
    test_filter: str = "",
    run_tests: bool = True,
    lfs: bool = True,
) -> dict[str, str]:
    """생성할 파일 상대 경로 → 내용 매핑 반환."""
    return {
        ".github/config/ue.toml": render_ue_toml(
            uproject,
            test_filter=test_filter,
            run_tests=run_tests,
            lfs=lfs,
        ),
        ".github/workflows/pr.yml": PR_YML,
        ".github/workflows/release.yml": RELEASE_YML,
        ".github/workflows/prune.yml": PRUNE_YML,
        ".github/actionlint.yaml": ACTIONLINT_YML,
        ".github/pull_request_template.md": PR_TEMPLATE_MD,
    }


def _check_gh_settings(
    gh_repo: str,
    gh_runner: Callable[[list[str]], str],
) -> tuple[list[str], list[str]]:
    raw_vars = gh_runner(["variable", "list", "-R", gh_repo, "--json", "name"])
    existing_vars = {item["name"] for item in json.loads(raw_vars or "[]")}
    raw_secrets = gh_runner(["secret", "list", "-R", gh_repo, "--json", "name"])
    existing_secrets = {item["name"] for item in json.loads(raw_secrets or "[]")}
    missing_vars = [name for name in REQUIRED_VARIABLES if name not in existing_vars]
    missing_secrets = [
        name for name in REQUIRED_SECRETS if name not in existing_secrets
    ]
    return missing_vars, missing_secrets


def init_repo(
    repo: Path,
    uproject: str,
    *,
    test_filter: str = "",
    run_tests: bool = True,
    lfs: bool = True,
    gh_repo: str = "",
    dry_run: bool = False,
    force: bool = False,
    gh_runner: Callable[[list[str]], str] = _default_gh_runner,
) -> dict[str, Any]:
    """대상 저장소에 공용 UE CI/CD 설정 및 호출 워크플로 생성."""
    files = build_files(
        uproject,
        test_filter=test_filter,
        run_tests=run_tests,
        lfs=lfs,
    )

    conflicts = [rel for rel in files if (repo / rel).exists()]
    if conflicts and not force:
        raise FileExistsError(
            f"기존 파일 충돌 ({', '.join(conflicts)}). 덮어쓰려면 --force 사용"
        )

    if not dry_run:
        for rel, content in files.items():
            dest = repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8", newline="\n")

    result: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "created": list(files.keys()),
        "required_variables": list(REQUIRED_VARIABLES),
        "optional_variables": list(OPTIONAL_VARIABLES),
        "required_secrets": list(REQUIRED_SECRETS),
        "optional_secrets": list(OPTIONAL_SECRETS),
    }

    if gh_repo:
        missing_vars, missing_secrets = _check_gh_settings(gh_repo, gh_runner)
        result["gh_repo"] = gh_repo
        result["missing_variables"] = missing_vars
        result["missing_secrets"] = missing_secrets

    return result


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="새 언리얼 프로젝트에 E4-Unreal/workflows-unreal 호출 파일 및 ue.toml 생성 CLI",
        epilog=(
            "예: python3 scripts/ue_init_repo.py --repo ../project-test "
            "--uproject ProjectTest/ProjectTest.uproject --gh-repo E4-Unreal/project-test --dry-run "
            "(종료 코드: 0 성공, 1 오류, 2 사용법 오류)"
        ),
    )
    parser.add_argument(
        "--repo", type=Path, required=True, help="대상 저장소 루트 경로"
    )
    parser.add_argument(
        "--uproject", required=True, help="저장소 루트 기준 .uproject 상대 경로"
    )
    parser.add_argument(
        "--test-filter",
        default="",
        help="Automation RunTests 필터 (기본: <ProjectName>.)",
    )
    parser.add_argument(
        "--no-tests", action="store_true", help="ci/release run_tests를 false로 설정"
    )
    parser.add_argument(
        "--no-lfs", action="store_true", help="lfs 체크아웃을 false로 설정"
    )
    parser.add_argument(
        "--gh-repo",
        default="",
        help="GitHub 저장소 (owner/name) — 지정 시 변수·시크릿 누락 점검",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="파일을 쓰지 않고 생성 대상만 출력"
    )
    parser.add_argument(
        "--force", action="store_true", help="기존 파일이 있어도 덮어쓰기"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        result = init_repo(
            args.repo,
            args.uproject,
            test_filter=args.test_filter,
            run_tests=not args.no_tests,
            lfs=not args.no_lfs,
            gh_repo=args.gh_repo,
            dry_run=args.dry_run,
            force=args.force,
        )
    except (ValueError, FileExistsError, subprocess.CalledProcessError) as exc:
        print(f"초기 도입 실패: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
