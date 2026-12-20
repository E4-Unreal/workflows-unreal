#!/usr/bin/env python3
"""UE Config/DefaultGame.ini ProjectVersion 안전 주입 CLI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SETTINGS_SECTION = "[/Script/EngineSettings.GeneralProjectSettings]"
VERSION_KEY = "ProjectVersion"


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _validate_version(version: str) -> str:
    if not version or not version.strip():
        raise ValueError("버전 문자열이 비어 있습니다")
    if "\r" in version or "\n" in version:
        raise ValueError("버전 문자열에 개행 문자를 포함할 수 없습니다")
    return version.strip()


def _detect_newline(text: str) -> str:
    if "\r\n" in text:
        return "\r\n"
    return "\n"


def _update_ini_text(content: str, version: str) -> tuple[str, str]:
    newline = _detect_newline(content)
    lines = content.splitlines()
    had_trailing_newline = content.endswith(("\n", "\r"))

    section_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip() == SETTINGS_SECTION:
            section_idx = idx
            break

    target_line = f"{VERSION_KEY}={version}"

    if section_idx is None:
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.append(SETTINGS_SECTION)
        lines.append(target_line)
        return newline.join(lines) + newline, "inserted"

    section_end = len(lines)
    for idx in range(section_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section_end = idx
            break

    for idx in range(section_idx + 1, section_end):
        stripped = lines[idx].lstrip()
        if stripped.startswith(f"{VERSION_KEY}="):
            lines[idx] = target_line
            out = newline.join(lines)
            if had_trailing_newline:
                out += newline
            return out, "updated"

    insert_at = section_end
    while insert_at > section_idx + 1 and lines[insert_at - 1].strip() == "":
        insert_at -= 1
    lines.insert(insert_at, target_line)
    out = newline.join(lines)
    if had_trailing_newline or insert_at == len(lines) - 1:
        out += newline
    return out, "inserted"


def inject_version(
    uproject: Path,
    version: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """uproject 기준 Config/DefaultGame.ini의 ProjectVersion을 안전하게 갱신한다."""
    clean_version = _validate_version(version)
    ini_path = uproject.parent / "Config" / "DefaultGame.ini"

    if not ini_path.exists():
        new_content = f"{SETTINGS_SECTION}\n{VERSION_KEY}={clean_version}\n"
        action = "created"
    else:
        raw = ini_path.read_text(encoding="utf-8")
        new_content, action = _update_ini_text(raw, clean_version)

    if not dry_run:
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(new_content, encoding="utf-8", newline="")

    return {
        "ok": True,
        "path": str(ini_path),
        "version": clean_version,
        "action": action,
    }


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="UE Config/DefaultGame.ini ProjectVersion 안전 주입 CLI",
        epilog=(
            "예: python3 scripts/ue_inject_version.py "
            "--uproject Sandbox/Sandbox.uproject --version 0.2.0.dev3-g1a2b3c4"
        ),
    )
    parser.add_argument(
        "--uproject",
        type=Path,
        required=True,
        help="대상 .uproject 파일 경로",
    )
    parser.add_argument(
        "--version",
        required=True,
        help="주입할 ProjectVersion 문자열",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="파일을 수정하지 않고 결과만 출력",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        result = inject_version(
            args.uproject,
            args.version,
            dry_run=args.dry_run,
        )
    except (ValueError, OSError) as exc:
        print(f"::error title=ue_inject_version::{exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
