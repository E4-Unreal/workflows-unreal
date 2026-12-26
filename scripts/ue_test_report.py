#!/usr/bin/env python3
"""UE Automation Test 결과(index.json) 판정 및 JUnit XML 변환 CLI."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# PR 이 만든 컨테이너 출력을 러너에서 읽으므로 링크·크기 제한
MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_RUN_BYTES = 1024 * 1024


def read_output(path: Path, limit: int) -> str:
    """링크·정션이 아닌 일반 파일을 크기 상한 안에서 읽기. 상위 폴더 링크도 거부."""
    for entry in (path.parent, path):
        info = entry.lstat()
        reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if stat.S_ISLNK(info.st_mode) or reparse:
            raise ValueError(f"{entry} 읽기 거부: 심볼릭 링크 또는 정션")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path} 읽기 거부: 일반 파일 아님")
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path} 읽기 거부: {limit:,}바이트 초과")
    return data.decode("utf-8-sig")


def _plain(value: object) -> str:
    """마크다운을 깨지 않는 한 줄 문자열."""
    return " ".join(str(value).replace("`", "'").split())[:200]


def format_workers(run_path: Path) -> str:
    """ue_run_tests.py 의 run.json 한 줄 요약. 파일이 없으면 빈 문자열."""
    try:
        data = json.loads(read_output(run_path, MAX_RUN_BYTES))
        counts = ", ".join(
            f"{_plain(name)} {int(count)}"
            for name, count in data.get("tests_per_worker", {}).items()
        )
        line = (
            f"- 워커: 시작 {int(data['launched'])}, 참여 {int(data.get('joined', 0))}, "
            f"다시 시작 {int(data.get('restarts', 0))}, "
            f"준비 {float(data.get('startup_seconds', 0)):.0f}초, "
            f"실행 {float(data.get('run_seconds', 0)):.0f}초"
        )
        if counts:
            line += f" (`{counts}`)"
        lines = [
            line,
            *(f"- 실행 실패: `{_plain(item)}`" for item in data.get("problems", [])[:10]),
        ]
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"\n- 워커 요약 읽기 실패: `{_plain(exc)}`\n"
    return "\n" + "\n".join(lines) + "\n"


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _entry_event(entry: dict[str, Any]) -> tuple[str, str]:
    """리포트 항목의 (종류, 문구). 키 대소문자 두 형식 허용."""
    event = entry.get("event") or entry.get("Event") or {}
    kind = event.get("type") or event.get("Type") or ""
    return str(kind), str(event.get("message") or event.get("Message") or "")


def _skip_reason(entries: list[dict[str, Any]], markers: Sequence[str]) -> str | None:
    """건너뜀 표시로 시작하는 첫 Info 문구. 없으면 None."""
    if not markers:
        return None
    for kind, message in map(_entry_event, entries):
        if kind == "Info" and message.startswith(tuple(markers)):
            return message
    return None


def parse_skip_markers(config_json: str) -> list[str]:
    """ue_config.py 출력 JSON 의 skip_markers. 빈 문자열이나 키 없음은 빈 목록."""
    if not config_json.strip():
        return []
    config = json.loads(config_json)
    markers = config.get("skip_markers", []) if isinstance(config, dict) else None
    if not isinstance(markers, list) or not all(isinstance(m, str) and m for m in markers):
        raise ValueError("설정 JSON 검증 실패: skip_markers 는 빈 값 없는 문자열 배열 필요")
    return markers


def convert_report(
    index_path: Path, junit_path: Path, skip_markers: Sequence[str] = ()
) -> dict[str, Any]:
    """UE index.json 파싱, JUnit XML 저장 및 요약 반환.

    skip_markers 로 시작하는 Info 항목이 있는 성공 테스트는 건너뜀으로 집계.
    """
    if not index_path.is_file():
        raise FileNotFoundError(f"테스트 리포트 조회 실패: {index_path} 없음")

    data = json.loads(read_output(index_path, MAX_INDEX_BYTES))
    tests = data.get("tests") or data.get("Tests") or []
    if not tests:
        raise ValueError("테스트 결과 검증 실패: 실행된 테스트 0건 (필터 또는 테스트 등록 확인 필요)")

    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", name="UnrealAutomationTests", tests=str(len(tests)))
    failed: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []

    for item in tests:
        name = (
            item.get("fullTestPath")
            or item.get("FullTestPath")
            or item.get("testDisplayName")
            or "unknown"
        )
        cls = item.get("testDisplayName") or item.get("TestName") or "UnrealTest"
        dur = str(item.get("duration") or item.get("Duration") or 0)
        state = item.get("state") or item.get("State") or "Unknown"
        tc = ET.SubElement(suite, "testcase", name=name, classname=cls, time=dur)
        entries = item.get("entries") or item.get("Entries") or []
        if state == "Success":
            reason = _skip_reason(entries, skip_markers)
            if reason is not None:
                ET.SubElement(tc, "skipped", message=reason)
                skipped.append({"name": name, "message": reason})
        else:
            msgs = [_entry_event(entry)[1] for entry in entries]
            fail_el = ET.SubElement(tc, "failure", message=f"state={state}")
            joined_msgs = "\n".join(msg for msg in msgs if msg)
            fail_el.text = joined_msgs
            failed.append(
                {
                    "name": name,
                    "state": state,
                    "message": joined_msgs.splitlines()[0] if joined_msgs else "",
                }
            )

    suite.set("failures", str(len(failed)))
    if skip_markers:
        suite.set("skipped", str(len(skipped)))
    junit_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = junit_path.with_suffix(".xml.tmp")
    ET.ElementTree(root).write(tmp_path, encoding="utf-8", xml_declaration=True)
    tmp_path.replace(junit_path)

    summary: dict[str, Any] = {
        "ok": len(failed) == 0,
        "total": len(tests),
        "failed": len(failed),
        "failures": failed,
        "junit": str(junit_path),
    }
    if skip_markers:
        summary["skipped"] = len(skipped)
        summary["skips"] = skipped
    return summary


def format_summary(summary: dict[str, Any], platform: str = "") -> str:
    """GitHub Step Summary용 마크다운 요약 표 생성."""
    title = f"### UE 자동화 테스트 결과 ({platform})" if platform else "### UE 자동화 테스트 결과"
    total = int(summary["total"])
    failed_count = int(summary["failed"])
    skipped_count = int(summary.get("skipped", 0))
    passed_count = max(0, total - failed_count - skipped_count)
    lines = [
        title,
        "",
        "| 항목 | 값 |",
        "|---|---|",
        f"| 총 테스트 | {total} |",
        f"| 성공 | {passed_count} |",
        f"| 실패 | {failed_count} |",
    ]
    if "skipped" in summary:
        lines.append(f"| 건너뜀 | {skipped_count} |")
    failures: list[dict[str, str]] = list(summary.get("failures") or [])
    if failures:
        lines.extend(["", "#### 실패 목록", ""])
        for item in failures[:20]:
            msg = str(item.get("message", "")).replace("`", "'").strip()
            suffix = f" — `{msg[:200]}`" if msg else ""
            lines.append(f"- `{item['name']}` ({item['state']}){suffix}")
        if len(failures) > 20:
            lines.append(f"- ... 외 {len(failures) - 20}건")
    skips: list[dict[str, str]] = list(summary.get("skips") or [])
    if skips:
        lines.extend(["", "<details><summary>건너뜀 목록</summary>", ""])
        for item in skips:
            reason = item["message"].replace("`", "'").splitlines()[0]
            lines.append(f"- `{item['name']}` — `{reason[:200]}`")
        lines.extend(["", "</details>"])
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="UE Automation Test 리포트 판정 및 JUnit XML 변환 CLI",
        epilog="예: python3 scripts/ue_test_report.py --index TestResults/index.json --junit TestResults/junit.xml --summary $GITHUB_STEP_SUMMARY",
    )
    parser.add_argument(
        "--index",
        type=Path,
        default=Path("TestResults/index.json"),
        help="UE index.json 경로",
    )
    parser.add_argument(
        "--junit",
        type=Path,
        default=Path("TestResults/junit.xml"),
        help="출력 JUnit XML 경로",
    )
    parser.add_argument(
        "--summary",
        type=Path,
        default=None,
        help="GitHub Step Summary 마크다운 파일 경로 (선택)",
    )
    parser.add_argument(
        "--platform",
        default="",
        help="요약 제목에 표시할 플랫폼 이름 (예: Linux, Win64)",
    )
    parser.add_argument(
        "--config-json",
        default=os.environ.get("CONFIG_JSON", ""),
        help="ue_config.py 출력 JSON. skip_markers 로 시작하는 Info 가 있는 테스트를 건너뜀으로 집계 (기본: 환경 변수 CONFIG_JSON, 없으면 집계 안 함)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        markers = parse_skip_markers(args.config_json)
        summary = convert_report(args.index, args.junit, markers)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"::error title=ue_test_report::{exc}", file=sys.stderr)
        if args.summary is not None:
            title = (
                f"### UE 자동화 테스트 결과 ({args.platform})"
                if args.platform
                else "### UE 자동화 테스트 결과"
            )
            with args.summary.open("a", encoding="utf-8") as fh:
                fh.write(f"{title}\n\n- 오류: `{exc}`\n")
                fh.write(format_workers(args.index.with_name("run.json")))
        return 1

    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(format_summary(summary, args.platform))
            fh.write(format_workers(args.index.with_name("run.json")))

    print(json.dumps(summary, ensure_ascii=False))
    if not summary["ok"]:
        for item in summary["failures"]:
            print(f"테스트 실패: {item['name']} ({item['state']})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
