#!/usr/bin/env python3
"""UE Automation Test 결과(index.json) 판정 및 JUnit XML 변환 CLI."""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def convert_report(index_path: Path, junit_path: Path) -> dict[str, Any]:
    """UE index.json 파싱, JUnit XML 저장 및 요약 반환."""
    if not index_path.is_file():
        raise FileNotFoundError(f"테스트 리포트 조회 실패: {index_path} 없음")

    data = json.loads(index_path.read_text(encoding="utf-8-sig"))
    tests = data.get("tests") or data.get("Tests") or []
    if not tests:
        raise ValueError("테스트 결과 검증 실패: 실행된 테스트 0건 (필터 또는 테스트 등록 확인 필요)")

    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", name="UnrealAutomationTests", tests=str(len(tests)))
    failed: list[dict[str, str]] = []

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
        if state != "Success":
            entries = item.get("entries") or item.get("Entries") or []
            msgs = [
                (
                    entry.get("event", entry.get("Event", {})).get("message")
                    or entry.get("event", entry.get("Event", {})).get("Message")
                    or ""
                )
                for entry in entries
            ]
            fail_el = ET.SubElement(tc, "failure", message=f"state={state}")
            fail_el.text = "\n".join(msg for msg in msgs if msg)
            failed.append({"name": name, "state": state})

    suite.set("failures", str(len(failed)))
    junit_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = junit_path.with_suffix(".xml.tmp")
    ET.ElementTree(root).write(tmp_path, encoding="utf-8", xml_declaration=True)
    tmp_path.replace(junit_path)

    return {
        "ok": len(failed) == 0,
        "total": len(tests),
        "failed": len(failed),
        "failures": failed,
        "junit": str(junit_path),
    }


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="UE Automation Test 리포트 판정 및 JUnit XML 변환 CLI",
        epilog="예: python3 scripts/ue_test_report.py --index TestResults/index.json --junit TestResults/junit.xml",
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
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        summary = convert_report(args.index, args.junit)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"::error title=ue_test_report::{exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, ensure_ascii=False))
    if not summary["ok"]:
        for item in summary["failures"]:
            print(f"테스트 실패: {item['name']} ({item['state']})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
