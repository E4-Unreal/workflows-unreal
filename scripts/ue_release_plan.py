#!/usr/bin/env python3
"""UE 릴리스 실행 모드 결정 CLI (개발판·정식판·dry run·무작업)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import ue_changes

RELEASE_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
LABEL_RE = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+\.dev[0-9]+)-g[0-9a-f]+")
FINAL_TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
# 정식판 vX.Y.Z, 개발판 vX.Y.Z.devN-g<sha> 및 옛 개발판 접두사(dev-·없음)
RELEASED_TAG_RE = re.compile(
    r"v[0-9]+\.[0-9]+\.[0-9]+|(?:dev-|v)?[0-9]+\.[0-9]+\.[0-9]+\.dev[0-9]+-g[0-9a-f]+"
)
ENV_KEYS = (
    "EVENT",
    "REF",
    "DEFAULT_BRANCH",
    "DRY_RUN",
    "SHA",
    "NEXT",
    "LABEL",
    "IS_RELEASE",
)


class PlanError(Exception):
    """릴리스 진행 불가 상태."""


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _result(mode: str, why: str, **values: str) -> dict[str, str]:
    base = {
        "mode": mode,
        "channel": "",
        "version": "",
        "tag": "",
        "create_tag": "false",
        "why": why,
    }
    return base | values


def _release_branch(env: Mapping[str, str]) -> str:
    ref = env["REF"]
    branch = ref.removeprefix("refs/heads/")
    allowed = branch != ref and (branch == env["DEFAULT_BRANCH"] or branch.startswith("release/"))
    return branch if allowed else ""


def _hand_tag_guide(tag: str, sha: str) -> str:
    return (
        f"워크플로 변경 커밋 수동 태그 필요: "
        f"git tag -a {tag} {sha} -m {tag} && git push origin {tag}"
    )


def decide(
    env: Mapping[str, str],
    tags: set[str],
    *,
    workflows_differ: bool = False,
    docs_only: bool = False,
) -> dict[str, str]:
    """시작 조건과 판 정보로 실행 모드 결정."""
    ref = env["REF"]
    default = env["DEFAULT_BRANCH"]
    tagged = env["IS_RELEASE"] == "true"
    label = env["LABEL"]
    dev_match = LABEL_RE.fullmatch(label)

    if env["EVENT"] == "push":
        if ref.startswith("refs/tags/"):
            name = ref.removeprefix("refs/tags/")
            if not tagged or name != f"v{label}":
                return _result("none", f"정식 태그(vX.Y.Z) 아님: {name}")
            return _result(
                "release",
                "수동 태그 push 전체 빌드",
                channel="release",
                version=label,
                tag=name,
            )
        if ref != f"refs/heads/{default}":
            return _result("none", f"기본 브랜치({default}) 아님: {ref}")
        if tagged:
            return _result("none", "정식 태그 커밋 개발판 생략")
        if not dev_match:
            raise PlanError(f"개발판 표기 검증 실패: {label}")
        if docs_only:
            return _result("none", "마지막 릴리스 이후 언리얼 빌드와 무관한 변경만 있음, 개발판 생략")
        return _result(
            "dev",
            "기본 브랜치 push 개발판",
            channel="dev",
            version=dev_match.group(1),
            tag=f"v{label}",
        )

    if env["EVENT"] != "workflow_dispatch":
        return _result("none", f"미지원 시작 조건: {env['EVENT']}")

    next_ver = env["NEXT"]
    tag = f"v{next_ver}"
    if env["DRY_RUN"] == "true":
        why = "정식 태그 커밋 확인(dry run)" if tagged else "다음 판 확인(dry run)"
        return _result(
            "dry",
            why,
            version=next_ver,
            tag=tag,
        )

    branch = _release_branch(env)
    if not branch:
        raise PlanError(f"브랜치 검증 실패: 정식판은 {default} 또는 release/* 전용 ({ref})")
    if tagged:
        raise PlanError(f"정식판 중복 실패: 이미 정식 태그 존재 ({label})")
    if not RELEASE_RE.fullmatch(next_ver):
        raise PlanError(f"다음 판 형식 검증 실패: {next_ver}")
    if tag in tags:
        raise PlanError(f"태그 중복 실패: {tag} 이미 다른 커밋에 존재")
    if workflows_differ:
        raise PlanError(_hand_tag_guide(tag, env["SHA"]))

    release = {
        "channel": "release",
        "version": next_ver,
        "tag": tag,
        "create_tag": "true",
    }
    if branch != default:
        return _result("release", f"{branch} 브랜치 전체 빌드", **release)
    return _result("release", "정식판 버전 주입 패키징", **release)


def _git_tags(repo: Path) -> set[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), "tag", "-l"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _workflows_differ(repo: Path, default_branch: str, sha: str) -> bool:
    base_ref = ""
    for cand in (f"origin/{default_branch}", default_branch):
        check = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=15,
        )
        if check.returncode == 0:
            base_ref = cand
            break
    if not base_ref:
        return False
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", base_ref, sha, "--", ".github/workflows"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return bool(diff.stdout.strip())


def _is_docs_path(path: str, config: Mapping[str, Any]) -> bool:
    """개발판을 만들 필요가 없는 경로. `[changes]` 가 있으면 PR 검사와 같은 규칙."""
    if not config.get("changes_docs"):
        return path.startswith(("docs/", ".github/workflows/")) or path.endswith(".md")
    rules = dict(config)
    # 릴리스에서 워크플로 변경은 패키지 내용과 무관
    rules["changes_docs"] = [*config["changes_docs"], ".github/workflows/**"]
    return not ue_changes.full_reason([path], rules, python_only=True)


def _git_stdout(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    ).stdout


def _nearest_tag(
    repo: Path, sha: str, pattern: re.Pattern[str], *, include_current: bool
) -> str:
    """pattern 에 맞는 가장 가까운 조상 태그 (없으면 빈 값)."""
    merged = _git_stdout(repo, "tag", "--merged", sha).splitlines()
    distances = {
        tag: int(_git_stdout(repo, "rev-list", "--count", f"refs/tags/{tag}..{sha}"))
        for tag in merged
        if pattern.fullmatch(tag)
    }
    if not include_current:
        distances = {tag: count for tag, count in distances.items() if count}
    return min(distances, key=lambda tag: distances[tag], default="")


def _previous_tag(repo: Path, sha: str, mode: str) -> str:
    """릴리즈 노트 시작점인 이전 판 태그 (정식판은 정식 태그만, 실패·없음은 빈 값)."""
    pattern = FINAL_TAG_RE if mode == "release" else RELEASED_TAG_RE
    try:
        # 재실행이면 현재 커밋에 이번 판 태그가 이미 존재
        return _nearest_tag(repo, sha, pattern, include_current=False)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"::warning title=ue_release_plan::이전 판 태그 조회 실패: {exc}", file=sys.stderr)
        return ""


def _docs_only(repo: Path, sha: str, config: Mapping[str, Any]) -> tuple[bool, str, str]:
    """(개발판 생략 여부, 비교한 태그, 문서 밖 첫 변경 경로).

    비교 대상은 가장 가까운 조상 릴리스 태그.
    판단 불가(태그 없음·git 실패)와 변경 0개(배포된 커밋 재실행)는 배포 쪽인 False.
    """
    try:
        nearest = _nearest_tag(repo, sha, RELEASED_TAG_RE, include_current=True)
        if not nearest:
            return False, "", ""
        # --no-renames: 코드가 docs/ 로 옮겨진 경우 원래 경로 삭제도 포함
        diff = _git_stdout(
            repo, "diff", "--no-renames", "--name-only", "-z", f"refs/tags/{nearest}", sha
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"::warning title=ue_release_plan::변경 파일 비교 실패, 배포 진행: {exc}", file=sys.stderr)
        return False, "", ""
    paths = [path for path in diff.split("\0") if path]
    first = next((path for path in paths if not _is_docs_path(path, config)), "")
    return bool(paths) and not first, nearest, first


def format_summary(
    plan: Mapping[str, str],
    env: Mapping[str, str],
    workflows_differ: bool,
    *,
    compared_tag: str = "",
    first_code_path: str = "",
) -> str:
    """GitHub Step Summary 마크다운 생성."""
    titles = {
        "dev": "개발판",
        "release": "정식판",
        "dry": "다음 판 확인 (dry run)",
        "none": "할 일 없음",
    }
    lines = [
        f"## {titles[plan['mode']]}",
        "",
        f"- 커밋: `{env['SHA']}`",
    ]
    if plan["tag"]:
        lines.append(f"- 판: `{plan['tag']}`")
    lines.append(f"- 방식: {plan['why']}")
    if compared_tag:
        lines.append(f"- 비교 기준: `{compared_tag}`")
    if first_code_path:
        lines.append(f"- 문서 밖 첫 변경: `{' '.join(first_code_path.split())}`")
    if plan["mode"] == "dry" and workflows_differ and env["IS_RELEASE"] != "true":
        lines.append(f"- 주의: {_hand_tag_guide(plan['tag'], env['SHA'])}")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="UE 릴리스 실행 모드 결정 CLI",
        epilog="예: EVENT=push REF=refs/heads/main ... python3 scripts/ue_release_plan.py --repo .",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="git 저장소 루트 경로")
    parser.add_argument("--github-output", type=Path, default=None, help="GITHUB_OUTPUT 파일 경로")
    parser.add_argument("--summary", type=Path, default=None, help="GITHUB_STEP_SUMMARY 파일 경로")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    missing = [key for key in ENV_KEYS if key not in os.environ]
    if missing:
        print(f"환경 변수 검증 실패: 누락 {', '.join(missing)}", file=sys.stderr)
        return 2

    env = {key: os.environ[key] for key in ENV_KEYS}

    try:
        tags = _git_tags(args.repo)
        wf_diff = (
            _workflows_differ(args.repo, env["DEFAULT_BRANCH"], env["SHA"])
            if env["EVENT"] == "workflow_dispatch"
            else False
        )
        # 설정이 없으면(옛 워크플로) 기본 문서 규칙
        config = json.loads(os.environ.get("CONFIG_JSON") or "{}")
        # decide 가 생략 판정을 쓰는 경우(기본 브랜치의 태그 없는 push)에만 비교
        dev_candidate = (
            env["EVENT"] == "push"
            and env["REF"] == f"refs/heads/{env['DEFAULT_BRANCH']}"
            and env["IS_RELEASE"] != "true"
        )
        docs_only, compared_tag, first_code_path = (
            _docs_only(args.repo, env["SHA"], config) if dev_candidate else (False, "", "")
        )
        plan = decide(env, tags, workflows_differ=wf_diff, docs_only=docs_only)
        publishes = plan["mode"] in ("dev", "release")
        plan["previous_tag"] = (
            _previous_tag(args.repo, env["SHA"], plan["mode"]) if publishes else ""
        )
    except (PlanError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        print(f"::error title=ue_release_plan::{exc}", file=sys.stderr)
        return 1

    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            for key, value in plan.items():
                fh.write(f"{key}={value}\n")
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(
                format_summary(
                    plan,
                    env,
                    wf_diff,
                    compared_tag=compared_tag,
                    first_code_path=first_code_path,
                )
            )

    print(json.dumps(plan, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
