#!/usr/bin/env python3
"""UE 릴리스 실행 모드 결정 CLI (개발판·정식판 승격·전체 빌드·dry run·무작업)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

RELEASE_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
LABEL_RE = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+\.dev[0-9]+)-g[0-9a-f]+")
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
        "dev_label": "",
        "reuse": "false",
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
        return _result(
            "dev",
            "기본 브랜치 push 개발판",
            channel="dev",
            version=dev_match.group(1),
            tag=label,
        )

    if env["EVENT"] != "workflow_dispatch":
        return _result("none", f"미지원 시작 조건: {env['EVENT']}")

    next_ver = env["NEXT"]
    tag = f"v{next_ver}"
    if env["DRY_RUN"] == "true":
        why = "정식 태그 커밋 확인(dry run)" if tagged else "다음 판 확인(dry run)"
        reuse = (
            "true"
            if (
                not tagged
                and _release_branch(env) == default
                and dev_match
                and env.get("FORCE_FULL_BUILD") != "true"
            )
            else "false"
        )
        return _result(
            "dry",
            why,
            version=next_ver,
            tag=tag,
            reuse=reuse,
            dev_label=label if reuse == "true" else "",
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
    if env.get("FORCE_FULL_BUILD") == "true":
        return _result("release", "수동 전체 빌드 요청(force_full_build)", **release)
    if not dev_match:
        return _result("release", f"개발판 표기 없음 전체 빌드: {label}", **release)
    return _result(
        "release",
        "main 개발판 승격(미존재 시 중단)",
        reuse="true",
        dev_label=label,
        **release,
    )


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


def format_summary(plan: Mapping[str, str], env: Mapping[str, str], workflows_differ: bool) -> str:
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
    if plan["reuse"] == "true" and plan["dev_label"]:
        lines.append(f"- 승격 대상 개발판: `{plan['dev_label']}`")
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
    env["FORCE_FULL_BUILD"] = os.environ.get("FORCE_FULL_BUILD", "false")

    try:
        tags = _git_tags(args.repo)
        wf_diff = (
            _workflows_differ(args.repo, env["DEFAULT_BRANCH"], env["SHA"])
            if env["EVENT"] == "workflow_dispatch"
            else False
        )
        plan = decide(env, tags, workflows_differ=wf_diff)
    except (PlanError, subprocess.CalledProcessError) as exc:
        print(f"::error title=ue_release_plan::{exc}", file=sys.stderr)
        return 1

    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            for key, value in plan.items():
                fh.write(f"{key}={value}\n")
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(format_summary(plan, env, wf_diff))

    print(json.dumps(plan, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
