#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6,<7"]
# ///
"""ue.toml `[dvc] targets` 내려받기 CLI.

키를 가진 채로 PR 내용을 읽으므로 저장소의 DVC 설정은 원격 주소(s3://)만 사용하고,
내려받는 동안 `.dvc/config` 를 새 설정으로 교체한 뒤 되돌림.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

DVC_SPEC = "dvc[s3]==3.67.1"
PYTHON_VERSION = "3.12"
TIMEOUT_SECONDS = 1800
KEY_ENVS = ("DVC_ACCESS_KEY", "DVC_SECRET_KEY")
ENDPOINT_RE = re.compile(r"https?://[A-Za-z0-9.-]+(:\d+)?/?")
REMOTE_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
REMOTE_URL_RE = re.compile(r"s3://[a-z0-9][a-z0-9.-]*(/[A-Za-z0-9_.-]+)*/?")


class DvcPullError(Exception):
    """내려받기를 시작하거나 끝낼 수 없는 사유."""


def find_uv() -> str | None:
    return shutil.which("uv")


def _utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def read_remote(dvc_dir: Path) -> tuple[str, str]:
    """저장소 `.dvc/config` 의 기본 원격 이름과 s3:// 주소."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string((dvc_dir / "config").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, configparser.Error) as exc:
        raise DvcPullError(f".dvc/config 읽기 실패: {type(exc).__name__}") from exc
    # DVC 는 원격 절 이름을 ['remote "이름"'] 로 기록
    sections = {name.strip("'"): parser[name] for name in parser.sections()}
    name = sections.get("core", {}).get("remote", "")
    if not REMOTE_NAME_RE.fullmatch(name):
        raise DvcPullError(".dvc/config 에 기본 원격([core] remote) 필요")
    url = sections.get(f'remote "{name}"', {}).get("url", "")
    if not REMOTE_URL_RE.fullmatch(url):
        raise DvcPullError(f".dvc/config 원격 {name} 의 url 은 s3://버킷/경로 형식 필요 ({url!r})")
    return name, url


def _has_key(node: Any, key: str) -> bool:
    if isinstance(node, dict):
        return key in node or any(_has_key(value, key) for value in node.values())
    if isinstance(node, list):
        return any(_has_key(value, key) for value in node)
    return False


def reject_imports(repo: Path) -> None:
    """`deps` 가 있는 .dvc 파일 거부. import 는 다른 저장소의 설정(접속 주소)으로 접속."""
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z", "--recurse-submodules", "--", "*.dvc"],
        check=True,
        capture_output=True,
        timeout=60,
    ).stdout.decode("utf-8")
    for rel in filter(None, listed.split("\0")):
        try:
            data = yaml.safe_load((repo / rel).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise DvcPullError(f"{rel} 읽기 실패: {type(exc).__name__}") from exc
        if _has_key(data, "deps"):
            raise DvcPullError(f"{rel} 거부: dvc import 파일(deps)은 지원하지 않음")


@contextmanager
def ci_config(dvc_dir: Path, name: str, url: str, endpoint: str) -> Iterator[None]:
    """`.dvc/config`·`config.local` 을 CI 전용 설정으로 교체하고 끝나면 원복."""
    paths = (dvc_dir / "config", dvc_dir / "config.local")
    saved = {path: path.read_bytes() for path in paths if path.is_file()}
    try:
        for path in paths:
            # 링크를 따라가 다른 파일에 쓰지 않도록 지우고 새로 만듦
            path.unlink(missing_ok=True)
        paths[0].write_text(
            "[core]\n"
            f"    remote = {name}\n"
            "    analytics = false\n"
            "    check_update = false\n"
            f"['remote \"{name}\"']\n"
            f"    url = {url}\n"
            f"    endpointurl = {endpoint}\n",
            encoding="utf-8",
        )
        yield
    finally:
        for path in paths:
            path.unlink(missing_ok=True)
        for path, content in saved.items():
            path.write_bytes(content)


def child_env(environ: dict[str, str], scratch: Path) -> dict[str, str]:
    """dvc 프로세스 환경. 러너에 남은 AWS·DVC 전역 설정 차단."""
    env = {
        key: value
        for key, value in environ.items()
        if not key.upper().startswith("AWS_") and key.upper() not in KEY_ENVS
    }
    env.update(
        AWS_ACCESS_KEY_ID=environ["DVC_ACCESS_KEY"],
        AWS_SECRET_ACCESS_KEY=environ["DVC_SECRET_KEY"],
        AWS_CONFIG_FILE=str(scratch / "aws-config"),
        AWS_SHARED_CREDENTIALS_FILE=str(scratch / "aws-credentials"),
        DVC_GLOBAL_CONFIG_DIR=str(scratch / "global"),
        DVC_SYSTEM_CONFIG_DIR=str(scratch / "system"),
        DVC_SITE_CACHE_DIR=str(scratch / "site"),
        # 분석 전송용 백그라운드 프로세스가 키를 물려받아 남지 않게 함
        DVC_NO_ANALYTICS="1",
    )
    return env


def pull(
    repo: Path,
    targets: list[str],
    endpoint: str,
    environ: dict[str, str],
    *,
    run: Callable[..., Any] = subprocess.run,
) -> None:
    """targets 내려받기. 실패 사유는 DvcPullError."""
    missing = [key for key in KEY_ENVS if not environ.get(key)]
    if missing:
        raise DvcPullError(
            f"시크릿 {', '.join(missing)} 없음: [dvc] 를 켠 저장소는 두 시크릿이 필요. "
            "호출 워크플로의 secrets 전달과 저장소 등록 확인 (fork·Dependabot PR 에는 전달되지 않음)"
        )
    if not ENDPOINT_RE.fullmatch(endpoint):
        raise DvcPullError(
            f"접속 주소 오류: 입력 artifacts_endpoint 에 http(s)://호스트 필요 ({endpoint!r})"
        )
    dvc_dir = repo / ".dvc"
    if dvc_dir.is_symlink() or not dvc_dir.is_dir():
        raise DvcPullError(".dvc 폴더 없음 (dvc init 결과를 커밋해야 함)")
    name, url = read_remote(dvc_dir)
    reject_imports(repo)
    uv = find_uv()
    if uv is None:
        raise DvcPullError("uv 실행 파일 없음")
    command = [uv, "tool", "run", "--no-config", "--python", PYTHON_VERSION, "--from", DVC_SPEC]
    command += ["dvc", "pull", "--recursive", "--", *targets]
    with tempfile.TemporaryDirectory() as scratch, ci_config(dvc_dir, name, url, endpoint):
        try:
            run(
                command,
                cwd=repo,
                env=child_env(environ, Path(scratch)),
                check=True,
                timeout=TIMEOUT_SECONDS,
            )
        except subprocess.CalledProcessError as exc:
            raise DvcPullError(f"dvc pull 실패 (종료 코드 {exc.returncode})") from exc
        except subprocess.TimeoutExpired as exc:
            raise DvcPullError(f"dvc pull 시간 초과 ({TIMEOUT_SECONDS}초)") from exc


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="ue.toml [dvc] targets 내려받기 (키: 환경 변수 DVC_ACCESS_KEY, DVC_SECRET_KEY)",
        epilog="예: uv run --script ue_dvc_pull.py --repo app --config-env CONFIG_JSON "
        "--endpoint https://s3.example.com (종료 코드: 0 성공, 1 실패, 2 사용법 오류)",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="대상 저장소 루트 경로")
    parser.add_argument("--config-env", required=True, help="ue_config.py 출력 JSON 환경 변수 이름")
    parser.add_argument("--endpoint", required=True, help="S3(MinIO) 접속 주소")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        targets = json.loads(os.environ.get(args.config_env) or "{}").get("dvc_targets")
        if not targets:
            raise DvcPullError(f"환경 변수 {args.config_env} 에 dvc_targets 없음")
        pull(args.repo, targets, args.endpoint, dict(os.environ))
    except (DvcPullError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"::error title=ue_dvc_pull::{exc}", file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "targets": targets}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
