#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["boto3>=1.35"]
# ///
"""UE 패키징 아티팩트 S3(MinIO) 멀티파트 업로드·확인·승격·개발판 정리 CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DEV_TAG_RE = re.compile(r"^(?:dev-|v)?(\d+)\.(\d+)\.(\d+)\.dev(\d+)-g([0-9a-f]+)$")
RELEASE_TAG_RE = re.compile(r"^v?\d+\.\d+\.\d+$")

MULTIPART_THRESHOLD = 64 * 1024 * 1024
MULTIPART_CHUNKSIZE = 64 * 1024 * 1024
MAX_CONCURRENCY = 4

# 진행 중인 발행과 실패한 작업 재실행 보호 (빌드 job 상한 3시간)
ORPHAN_MIN_AGE = timedelta(hours=24)
RELEASE_FIELDS = (
    ".[] | {tagName: .tag_name, isPrerelease: .prerelease, createdAt: .created_at} | tojson"
)


# gh 일시 오류 재시도 간격 (초). 시도 횟수 = 간격 수 + 1
GH_RETRY_DELAYS = (2.0, 5.0)
sleep = time.sleep
run_command = subprocess.run


class GhError(RuntimeError):
    """gh 실행 실패. 메시지에 gh 의 오류 문구 포함."""


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _first_env(names: tuple[str, ...]) -> str:
    return next((value for name in names if (value := os.environ.get(name))), "")


def _make_s3_client(
    endpoint: str,
    *,
    access_envs: tuple[str, ...] = ("ARTIFACTS_ACCESS_KEY", "AWS_ACCESS_KEY_ID"),
    secret_envs: tuple[str, ...] = ("ARTIFACTS_SECRET_KEY", "AWS_SECRET_ACCESS_KEY"),
    connect_timeout: int = 30,
    read_timeout: int = 300,
    max_attempts: int = 3,
) -> Any:
    """S3 클라이언트 생성. 키는 환경 변수 이름으로만 받음 (ue_screens_cache.py 공용)."""
    import boto3
    from botocore.config import Config

    access_key, secret_key = _first_env(access_envs), _first_env(secret_envs)
    if not access_key or not secret_key:
        raise ValueError(f"S3 인증 실패: {access_envs[0]}/{secret_envs[0]} 누락")
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            retries={"max_attempts": max_attempts},
        ),
    )


def _transfer_config() -> Any:
    from boto3.s3.transfer import TransferConfig

    return TransferConfig(
        multipart_threshold=MULTIPART_THRESHOLD,
        multipart_chunksize=MULTIPART_CHUNKSIZE,
        max_concurrency=MAX_CONCURRENCY,
    )


def sha256_file(path: Path) -> str:
    """파일 SHA256 계산."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_dev_sort_key(tag: str, created_at: str = "") -> tuple[int, int, int, int, str] | None:
    """개발판 태그 숫자 정렬 키 반환 (정식판·비대상은 None)."""
    if RELEASE_TAG_RE.fullmatch(tag):
        return None
    match = DEV_TAG_RE.fullmatch(tag)
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        int(match.group(4)),
        created_at,
    )


def strip_dev_prefix(tag: str) -> str:
    """구 dev- 접두사 제거해 S3 폴더 라벨 추출."""
    return tag[4:] if tag.startswith("dev-") else tag


def _version_label(tag: str) -> str:
    """태그와 S3 폴더 대조용 이름. 옛 표기는 dev-·v 유무가 서로 다름."""
    return strip_dev_prefix(tag).removeprefix("v")


def select_prune_targets(releases: list[dict[str, Any]], keep: int) -> list[dict[str, Any]]:
    """최신 keep개 초과 개발판 삭제 후보 선정 (숫자 튜플 내림차순)."""
    candidates: list[tuple[tuple[int, int, int, int, str], dict[str, Any]]] = []
    for rel in releases:
        if not rel.get("isPrerelease"):
            continue
        tag = str(rel.get("tagName", ""))
        key = parse_dev_sort_key(tag, str(rel.get("createdAt", "")))
        if key is None:
            continue
        candidates.append((key, rel))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [rel for _, rel in candidates[keep:]]


def _list_prefix_objects(s3: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects.extend(page.get("Contents", []))
    return objects


def select_orphan_folders(
    objects: list[dict[str, Any]],
    repo_name: str,
    releases: list[dict[str, Any]],
    now: datetime,
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """릴리스 없는 개발판 폴더를 (삭제 대상 폴더별 객체, 최근이라 유지할 폴더)로 구분."""
    released = {_version_label(str(rel.get("tagName", ""))) for rel in releases}
    folders: dict[str, list[dict[str, Any]]] = {}
    for obj in objects:
        repo, _, path = str(obj["Key"]).partition("/")
        folder, slash, _ = path.partition("/")
        # 정식판과 모르는 이름은 정렬 키 없음
        if repo == repo_name and slash and parse_dev_sort_key(folder) and _version_label(folder) not in released:
            folders.setdefault(folder, []).append(obj)

    recent = [
        folder
        for folder, objs in folders.items()
        if any(
            (modified := obj.get("LastModified")) is None or now - modified < ORPHAN_MIN_AGE
            for obj in objs
        )
    ]
    return (
        {folder: objs for folder, objs in sorted(folders.items()) if folder not in recent},
        sorted(recent),
    )


def _delete_objects(s3: Any, bucket: str, objects: list[dict[str, Any]]) -> None:
    for start in range(0, len(objects), 1000):
        batch = [{"Key": obj["Key"]} for obj in objects[start : start + 1000]]
        response = s3.delete_objects(Bucket=bucket, Delete={"Objects": batch})
        if errors := response.get("Errors"):
            first = errors[0]
            raise OSError(
                f"S3 객체 삭제 실패: {len(errors)}개 거부, "
                f"첫 오류 {first.get('Key')} {first.get('Code')}"
            )


def _run_gh(args: list[str]) -> str:
    proc = run_command(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or "오류 문구 없음"
        raise GhError(f"gh {' '.join(args[:3])} 실패 (exit {proc.returncode}): {detail}")
    return proc.stdout


def _delete_release(gh_runner: Any, repo: str, tag: str) -> None:
    """Release 와 태그 삭제. 앞선 시도에서 Release 만 지워졌으면 태그만 삭제."""
    release_args = ["release", "delete", tag, "-R", repo, "--yes", "--cleanup-tag"]
    tag_args = ["api", "-X", "DELETE", f"repos/{repo}/git/refs/tags/{tag}"]
    command = release_args
    for delay in (*GH_RETRY_DELAYS, None):
        try:
            gh_runner(command)
            return
        except (GhError, subprocess.TimeoutExpired) as exc:
            reason = str(exc).lower()
            if command is tag_args and "reference does not exist" in reason:
                return
            if delay is None:
                raise
            if "release not found" in reason:
                command = tag_args
            print(f"{tag} 삭제 재시도 ({delay:g}초 뒤): {exc}", file=sys.stderr)
            sleep(delay)


def cmd_upload(args: argparse.Namespace, s3: Any | None = None) -> dict[str, Any]:
    """대용량 아티팩트 멀티파트 업로드."""
    file_path: Path = args.file
    if not file_path.is_file():
        raise FileNotFoundError(f"아티팩트 조회 실패: {file_path} 없음")

    size_bytes = file_path.stat().st_size
    digest = sha256_file(file_path)
    key = f"{args.repo_name}/{args.label}/{file_path.name}"
    client = s3 or _make_s3_client(args.endpoint)
    client.upload_file(
        str(file_path),
        args.bucket,
        key,
        ExtraArgs={"Metadata": {"sha256": digest}},
        Config=_transfer_config(),
    )
    result = {
        "ok": True,
        "bucket": args.bucket,
        "key": key,
        "filename": file_path.name,
        "size_bytes": size_bytes,
        "sha256": digest,
        "url": f"{args.endpoint.rstrip('/')}/{args.bucket}/{key}",
    }
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"filename={file_path.name}\n")
            fh.write(f"sha256={digest}\n")
            fh.write(f"size_bytes={size_bytes}\n")
    return result


def cmd_check(args: argparse.Namespace, s3: Any | None = None) -> dict[str, Any]:
    """발행할 파일이 모두 저장소에 있는지 확인."""
    client = s3 or _make_s3_client(args.endpoint)
    prefix = f"{args.repo_name}/{args.label}/"
    stored = {str(obj["Key"]) for obj in _list_prefix_objects(client, args.bucket, prefix)}
    missing = [name for name in args.file if f"{prefix}{name}" not in stored]
    if missing:
        raise FileNotFoundError(
            f"업로드 파일 확인 실패: s3://{args.bucket}/{prefix} 에 {', '.join(missing)} 없음. "
            "정리된 개발판이면 실패한 작업만 재실행하지 말고 전체 작업 재실행 필요"
        )
    return {"ok": True, "label": args.label, "files": list(args.file)}


def _parse_release_sha256_map(body: str) -> dict[str, str]:
    """Release 본문에서 파일명→SHA256 매핑 추출."""
    mapping: dict[str, str] = {}
    current_file = ""
    file_re = re.compile(r"\[([^\]]+\.(?:zip|tar\.gz))\]\(")
    sha_re = re.compile(r"SHA256:\s*`([0-9a-f]{64})`")
    for line in body.splitlines():
        m_file = file_re.search(line)
        if m_file:
            current_file = m_file.group(1)
            continue
        m_sha = sha_re.search(line)
        if m_sha and current_file:
            mapping[current_file] = m_sha.group(1)
            current_file = ""
    return mapping


def _classify_artifact(
    dst_name: str,
    all_stems: set[str],
    project_name: str = "",
) -> str:
    """아티팩트 파일명을 client/server + OS 로 분류."""
    for os_name in ("Win64", "Linux"):
        marker = f"-{os_name}-"
        if marker not in dst_name:
            continue
        stem = dst_name.split(marker, 1)[0]
        if project_name:
            if stem == f"{project_name}Server":
                return f"server_{os_name.lower()}"
            if stem == project_name:
                return f"client_{os_name.lower()}"
        if stem.endswith("Server") and stem.removesuffix("Server") in all_stems:
            return f"server_{os_name.lower()}"
        return f"client_{os_name.lower()}"
    return ""


def cmd_promote(
    args: argparse.Namespace,
    s3: Any | None = None,
    gh_runner: Any = _run_gh,
) -> dict[str, Any]:
    """같은 커밋 개발판 아티팩트를 정식판 경로로 멀티파트 복사 승격."""
    dev_label: str = args.dev_label
    release_tag: str = args.release_tag
    expected_sha: str = args.expected_sha
    project_name: str = str(getattr(args, "project_name", "") or "").strip()

    rel_json = gh_runner(
        ["release", "view", dev_label, "-R", args.repo, "--json", "tagName,targetCommitish,body"]
    )
    rel_data = json.loads(rel_json)
    rel_sha = str(rel_data.get("targetCommitish", ""))
    if (
        expected_sha
        and rel_sha
        and not rel_sha.startswith(expected_sha[:7])
        and rel_sha != expected_sha
    ):
        tag_sha = gh_runner(
            ["api", f"repos/{args.repo}/git/ref/tags/{dev_label}", "--jq", ".object.sha"]
        ).strip()
        if tag_sha != expected_sha:
            raise ValueError(
                f"개발판 커밋 검증 실패: {dev_label} ({tag_sha}) != 요청 커밋 ({expected_sha})"
            )

    sha_map = _parse_release_sha256_map(str(rel_data.get("body", "")))
    client = s3 or _make_s3_client(args.endpoint)
    src_prefix = f"{args.repo_name}/{dev_label}/"
    src_objs = _list_prefix_objects(client, args.bucket, src_prefix)
    if not src_objs:
        raise ValueError(f"개발판 아티팩트 조회 실패: s3://{args.bucket}/{src_prefix} 객체 없음")

    all_stems: set[str] = set()
    for obj in src_objs:
        src_name = Path(str(obj["Key"])).name
        if not src_name:
            continue
        dst_name = src_name.replace(dev_label, release_tag)
        for os_name in ("Win64", "Linux"):
            marker = f"-{os_name}-"
            if marker in dst_name:
                all_stems.add(dst_name.split(marker, 1)[0])

    promoted: list[dict[str, Any]] = []
    win_file = ""
    win_sha = ""
    linux_file = ""
    linux_sha = ""
    win_server_file = ""
    win_server_sha = ""
    linux_server_file = ""
    linux_server_sha = ""

    for obj in src_objs:
        src_key = str(obj["Key"])
        src_name = Path(src_key).name
        if not src_name:
            continue
        dst_name = src_name.replace(dev_label, release_tag)
        dst_key = f"{args.repo_name}/{release_tag}/{dst_name}"

        head = client.head_object(Bucket=args.bucket, Key=src_key)
        digest = head.get("Metadata", {}).get("sha256") or sha_map.get(src_name, "")
        extra = (
            {"Metadata": {"sha256": digest}, "MetadataDirective": "REPLACE"}
            if digest
            else None
        )
        client.copy(
            {"Bucket": args.bucket, "Key": src_key},
            args.bucket,
            dst_key,
            ExtraArgs=extra,
            Config=_transfer_config(),
        )
        promoted.append(
            {
                "source": src_key,
                "target": dst_key,
                "filename": dst_name,
                "size_bytes": int(obj.get("Size", 0)),
                "sha256": digest,
            }
        )
        kind = _classify_artifact(dst_name, all_stems, project_name)
        if kind == "server_win64":
            win_server_file, win_server_sha = dst_name, digest
        elif kind == "server_linux":
            linux_server_file, linux_server_sha = dst_name, digest
        elif kind == "client_win64":
            win_file, win_sha = dst_name, digest
        elif kind == "client_linux":
            linux_file, linux_sha = dst_name, digest

    result = {
        "ok": True,
        "dev_label": dev_label,
        "release_tag": release_tag,
        "promoted": promoted,
        "win_file": win_file,
        "win_sha": win_sha,
        "linux_file": linux_file,
        "linux_sha": linux_sha,
    }
    if win_server_file:
        result["win_server_file"] = win_server_file
        result["win_server_sha"] = win_server_sha
    if linux_server_file:
        result["linux_server_file"] = linux_server_file
        result["linux_server_sha"] = linux_server_sha
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"win_file={win_file}\n")
            fh.write(f"win_sha={win_sha}\n")
            fh.write(f"linux_file={linux_file}\n")
            fh.write(f"linux_sha={linux_sha}\n")
            if win_server_file:
                fh.write(f"win_server_file={win_server_file}\n")
                fh.write(f"win_server_sha={win_server_sha}\n")
            if linux_server_file:
                fh.write(f"linux_server_file={linux_server_file}\n")
                fh.write(f"linux_server_sha={linux_server_sha}\n")
    return result


def prepare_archive_dir(archive_dir: Path, folder_name: str) -> dict[str, Any]:
    """UE BuildArchive 최상위 폴더명을 아카이브 파일명(확장자 제외)으로 정규화."""
    name = folder_name.strip()
    if (
        not name
        or name in (".", "..")
        or any(ch in name for ch in ("/", "\\", "\n", "\r"))
    ):
        raise ValueError(f"폴더명 검증 실패: {folder_name!r}")
    if not archive_dir.is_dir():
        raise FileNotFoundError(f"아카이브 디렉토리 조회 실패: {archive_dir} 없음")

    entries = sorted(archive_dir.iterdir(), key=lambda p: p.name)
    if not entries:
        raise ValueError(f"아카이브 대상 디렉토리가 비어 있음: {archive_dir}")

    target = archive_dir / name
    if len(entries) == 1 and entries[0].is_dir():
        if entries[0].name == name:
            action = "unchanged"
        else:
            entries[0].rename(target)
            action = "renamed"
    else:
        target.mkdir(exist_ok=True)
        for entry in entries:
            if entry == target:
                continue
            entry.rename(target / entry.name)
        action = "wrapped"

    return {
        "ok": True,
        "folder_name": name,
        "action": action,
        "path": str(target),
    }


def cmd_prepare_dir(args: argparse.Namespace) -> dict[str, Any]:
    """아카이브 최상위 폴더명 정규화 서브커맨드."""
    return prepare_archive_dir(args.archive_dir, args.folder_name)


def cmd_prune(
    args: argparse.Namespace,
    s3: Any | None = None,
    gh_runner: Any = _run_gh,
    now: datetime | None = None,
) -> dict[str, Any]:
    """최신 keep개 초과 개발판 Release·태그·S3 객체와 릴리스 없는 개발판 폴더 정리."""
    if args.keep <= 0:
        raise ValueError(f"keep 검증 실패: 양의 정수 필요 ({args.keep})")
    if not args.repo_name or args.repo.rpartition("/")[2] != args.repo_name:
        raise ValueError(
            f"저장소 검증 실패: --repo-name({args.repo_name!r})이 "
            f"--repo({args.repo!r})의 이름과 다름"
        )

    # 릴리스 없는 폴더를 가리려면 전체 목록 필요. 조회 실패는 예외로 끝나 삭제 0건
    raw = gh_runner(
        [
            "api",
            "--paginate",
            f"repos/{args.repo}/releases?per_page=100",
            "--jq",
            RELEASE_FIELDS,
        ]
    )
    releases = [json.loads(line) for line in raw.splitlines() if line.strip()]
    targets = select_prune_targets(releases, args.keep)
    client = s3 or _make_s3_client(args.endpoint)

    deleted: list[dict[str, Any]] = []
    total_reclaimed = 0

    for rel in targets:
        tag = str(rel["tagName"])
        label = strip_dev_prefix(tag)
        if RELEASE_TAG_RE.fullmatch(tag) or RELEASE_TAG_RE.fullmatch(label):
            continue
        prefix = f"{args.repo_name}/{label}/"
        objs = _list_prefix_objects(client, args.bucket, prefix)
        size_sum = sum(int(o.get("Size", 0)) for o in objs)
        total_reclaimed += size_sum
        if not args.dry_run:
            _delete_objects(client, args.bucket, objs)
            _delete_release(gh_runner, args.repo, tag)
        deleted.append(
            {
                "tag": tag,
                "label": label,
                "s3_objects": len(objs),
                "size_bytes": size_sum,
            }
        )

    stored = _list_prefix_objects(client, args.bucket, f"{args.repo_name}/")
    orphans, recent = select_orphan_folders(
        stored, args.repo_name, releases, now or datetime.now(UTC)
    )
    orphan_deleted: list[dict[str, Any]] = []
    for folder, objs in orphans.items():
        if not args.dry_run:
            _delete_objects(client, args.bucket, objs)
        orphan_deleted.append(
            {
                "label": folder,
                "s3_objects": len(objs),
                "size_bytes": sum(int(o.get("Size", 0)) for o in objs),
            }
        )

    return {
        "ok": True,
        "dry_run": args.dry_run,
        "keep": args.keep,
        "delete_count": len(deleted),
        "reclaimed_bytes": total_reclaimed,
        "delete": deleted,
        "orphans": {
            "delete_count": len(orphan_deleted),
            "reclaimed_bytes": sum(item["size_bytes"] for item in orphan_deleted),
            "delete": orphan_deleted,
            "recent": recent,
        },
    }


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="UE 패키징 아티팩트 S3(MinIO) 업로드·확인·승격·개발판 정리 CLI",
        epilog="예: uv run --script scripts/ue_artifacts.py prune --repo org/repo --repo-name repo --endpoint https://... --bucket unreal --keep 5 --dry-run",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser("upload", help="아티팩트 멀티파트 업로드")
    p_up.add_argument("--file", type=Path, required=True, help="업로드할 아카이브 파일 경로")
    p_up.add_argument("--repo-name", required=True, help="S3 경로용 저장소 이름")
    p_up.add_argument("--label", required=True, help="버전 라벨(폴더명)")
    p_up.add_argument("--endpoint", required=True, help="S3 엔드포인트 URL")
    p_up.add_argument("--bucket", default="unreal", help="S3 버킷 이름")
    p_up.add_argument("--github-output", type=Path, default=None, help="GITHUB_OUTPUT 파일 경로")

    p_ck = sub.add_parser("check", help="발행할 파일이 모두 업로드돼 있는지 확인")
    p_ck.add_argument("--repo-name", required=True, help="S3 경로용 저장소 이름")
    p_ck.add_argument("--label", required=True, help="버전 라벨(폴더명)")
    p_ck.add_argument("--file", action="append", required=True, help="파일 이름 (반복 가능)")
    p_ck.add_argument("--endpoint", required=True, help="S3 엔드포인트 URL")
    p_ck.add_argument("--bucket", default="unreal", help="S3 버킷 이름")

    p_pr = sub.add_parser("promote", help="개발판 아티팩트를 정식판 경로로 멀티파트 승격")
    p_pr.add_argument("--repo", required=True, help="GitHub 저장소 (owner/name)")
    p_pr.add_argument("--repo-name", required=True, help="S3 경로용 저장소 이름")
    p_pr.add_argument("--dev-label", required=True, help="승격 원본 개발판 태그")
    p_pr.add_argument("--release-tag", required=True, help="대상 정식판 태그 (vX.Y.Z)")
    p_pr.add_argument("--expected-sha", default="", help="기대 커밋 SHA")
    p_pr.add_argument("--project-name", default="", help="클라이언트/서버 이름 구분용 프로젝트 이름")
    p_pr.add_argument("--endpoint", required=True, help="S3 엔드포인트 URL")
    p_pr.add_argument("--bucket", default="unreal", help="S3 버킷 이름")
    p_pr.add_argument("--github-output", type=Path, default=None, help="GITHUB_OUTPUT 파일 경로")

    p_dir = sub.add_parser("prepare-dir", help="아카이브 최상위 폴더명 정규화")
    p_dir.add_argument("--archive-dir", type=Path, required=True, help="UE BuildArchive 디렉토리 경로")
    p_dir.add_argument("--folder-name", required=True, help="정규화할 최상위 폴더명")

    p_rm = sub.add_parser("prune", help="오래된 개발판 Release·태그·S3 객체와 릴리스 없는 개발판 폴더 정리")
    p_rm.add_argument("--repo", required=True, help="GitHub 저장소 (owner/name)")
    p_rm.add_argument("--repo-name", required=True, help="S3 경로용 저장소 이름")
    p_rm.add_argument("--endpoint", required=True, help="S3 엔드포인트 URL")
    p_rm.add_argument("--bucket", default="unreal", help="S3 버킷 이름")
    p_rm.add_argument("--keep", type=int, default=5, help="유지할 최신 개발판 개수")
    p_rm.add_argument("--dry-run", action="store_true", help="삭제하지 않고 대상 목록만 출력")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        if args.command == "upload":
            out = cmd_upload(args)
        elif args.command == "check":
            out = cmd_check(args)
        elif args.command == "promote":
            out = cmd_promote(args)
        elif args.command == "prepare-dir":
            out = cmd_prepare_dir(args)
        else:
            out = cmd_prune(args)
    except Exception as exc:
        print(f"::error title=ue_artifacts::{exc}", file=sys.stderr)
        return 1

    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
