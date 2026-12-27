#!/usr/bin/env python3
"""이전 판 이후 병합된 PR 로 GitHub Release 본문을 만드는 CLI (읽기 전용 조회)."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote

CATEGORIES = ("추가", "개선", "수정", "제거")
TYPE_CATEGORY = {"feat": "추가", "fix": "수정", "perf": "개선", "refactor": "개선"}
MAX_DETAILED_PRS = 30
MAX_COMPARISONS = 10
MAX_PR_QUERIES = 100  # 화면 비교를 찾을 최근 PR 수
QUERY_JOBS = 4  # GitHub API 속도 제한 고려
PER_PAGE = 100
MAX_BODY_CHARS = 120_000  # GitHub Release 본문 한도 125,000자

DEV_TAG_SHA_RE = re.compile(r"\.dev[0-9]+-g([0-9a-f]+)$")
PR_TITLE_RE = re.compile(r"(?P<title>.*\S)\s*\(#(?P<number>[0-9]+)\)")
TYPE_RE = re.compile(r"(?P<type>[A-Za-z]+)(?:\([^)]*\))?!?:\s*(?P<text>.+)")
NOTE_RE = re.compile(
    rf"\s*[-*+]\s+\**(?P<category>{'|'.join(CATEGORIES)})\**\s*[:：]\**\s*(?P<text>.*\S)\s*"
)
BOLD_LINE_RE = re.compile(r"\s*\*\*(?P<title>.+?)\*\*\s*")
IMAGE_RE = re.compile(r"!\[|<img\b", re.IGNORECASE)
CODE_SPAN = r"(?<!`)(?P<ticks>`+)(?!`)[^\n]*?(?<!`)(?P=ticks)(?!`)"
# 코드 블록·인라인 코드·주석 중 먼저 시작한 것 우선, 닫히지 않으면 GitHub 표시처럼 끝까지
HIDDEN_RE = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[^`\n]*$.*?(?:^[ \t]*(?P=fence)[`~]*[ \t]*$|\Z)"
    rf"|(?P<code>{CODE_SPAN})"
    r"|<!--.*?(?:-->|\Z)",
    re.MULTILINE | re.DOTALL,
)
CODE_OR_LT_RE = re.compile(rf"(?P<code>{CODE_SPAN})|<")

# 기준 화면 폴더 안 상대 경로: 화면 테스트(<장면>/<플랫폼>/<렌더러>/Approved.png) 또는 옛 형식(<장면>.jpg)
SCENE_FILE_RE = re.compile(
    r"(?P<test>[A-Za-z0-9_-]+)/[A-Za-z0-9_]+/[A-Za-z0-9_]+/Approved\.png"
    r"|(?P<jpg>[A-Za-z0-9_-]+)\.jpg"
)
CONFIG_PATH = ".github/config/ue.toml"

GhRunner = Callable[[list[str]], str]


class PullRequest(NamedTuple):
    """main 병합 커밋 하나에 대응하는 PR."""

    number: int
    title: str
    sha: str


class Asset(NamedTuple):
    """다운로드 절에 적을 파일."""

    platform: str
    filename: str
    sha256: str
    url: str


class ScreenSource(NamedTuple):
    """기준 화면을 찾을 저장소 체크아웃과 ue.toml [screens] 설정."""

    repo_dir: Path
    settings: dict[str, Any]


class ScreenChanges(NamedTuple):
    """두 판 사이의 기준 화면 변화."""

    blocks: list[str]
    shown: int  # 사진을 실은 장면 수


NO_SCREENS = ScreenChanges([], 0)


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _run_gh(args: list[str]) -> str:
    return subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=20,
    ).stdout


def _reason(exc: Exception) -> str:
    detail = getattr(exc, "stderr", None)
    return str(detail or exc)


def _warn(message: str) -> None:
    line = " ".join(message.split()).replace("%", "%25")
    print(f"::warning title=ue_release_notes::{line}", file=sys.stderr)


def _escape_html(text: str) -> str:
    """제목·항목의 태그가 뒤따르는 본문을 가리지 않게 인라인 코드 밖 `<` 치환."""
    return CODE_OR_LT_RE.sub(lambda m: m["code"] or "&lt;", text)


def _compare_ref(tag: str) -> str:
    """비교에 쓸 ref. 개발판 태그는 정리 때 지워지므로 태그에 든 커밋 sha 사용."""
    match = DEV_TAG_SHA_RE.search(tag)
    return match[1] if match else tag


def fetch_commits(repo: str, previous_tag: str, sha: str, gh: GhRunner) -> list[dict[str, Any]]:
    """이전 태그(없으면 처음)부터 sha 까지의 커밋을 최신순으로 조회."""
    commits: list[dict[str, Any]] = []
    page = 1
    if not previous_tag:
        while True:
            path = f"repos/{repo}/commits?sha={quote(sha, safe='')}&per_page={PER_PAGE}&page={page}"
            batch = json.loads(gh(["api", path]))
            commits += batch
            if len(batch) < PER_PAGE:
                return commits
            page += 1

    # 새 태그는 발행 때 생기므로 태그 대신 sha 로 비교
    base = f"repos/{repo}/compare/{quote(_compare_ref(previous_tag), safe='')}...{quote(sha, safe='')}"
    while True:
        data = json.loads(gh(["api", f"{base}?per_page={PER_PAGE}&page={page}"]))
        commits += data["commits"]
        if len(commits) >= data["total_commits"]:
            break
        if not data["commits"]:
            _warn(f"커밋 일부 누락: {len(commits)}/{data['total_commits']}개만 조회")
            break
        page += 1
    return commits[::-1]


def pull_requests(commits: list[dict[str, Any]]) -> list[PullRequest]:
    """커밋 제목 끝 (#번호) 로 PR 목록 구성 (같은 PR 은 최신 커밋 하나)."""
    found: dict[int, PullRequest] = {}
    for commit in commits:
        subject = commit["commit"]["message"].partition("\n")[0].strip()
        match = PR_TITLE_RE.fullmatch(subject)
        if match:
            number = int(match["number"])
            found.setdefault(number, PullRequest(number, match["title"], commit["sha"]))
    return list(found.values())


def fetch_bodies(repo: str, prs: list[PullRequest], gh: GhRunner) -> dict[int, str]:
    """PR 본문 조회. 실패한 PR 은 결과에서 제외."""

    def fetch(pr: PullRequest) -> str | Exception:
        try:
            return json.loads(gh(["api", f"repos/{repo}/pulls/{pr.number}"]))["body"] or ""
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as exc:
            return exc

    with ThreadPoolExecutor(max_workers=QUERY_JOBS) as pool:
        results = list(zip(prs, pool.map(fetch, prs)))
    failed = [(pr, body) for pr, body in results if isinstance(body, Exception)]
    if failed:
        numbers = ", ".join(f"#{pr.number}" for pr, _ in failed)
        _warn(f"PR 본문 조회 실패, 커밋 제목으로 대체: {numbers} ({_reason(failed[0][1])})")
    return {pr.number: body for pr, body in results if isinstance(body, str)}


def extract_section(body: str, heading: str) -> str:
    """PR 본문에서 `## <heading>` 절 추출 (양식 주석·코드 블록 제외)."""
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    text = HIDDEN_RE.sub(lambda m: m["code"] or "", text)
    match = re.search(
        rf"^##[ \t]+{re.escape(heading)}[ \t]*$(?P<section>.*?)(?=^##?[ \t]|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    return match["section"].strip() if match else ""


def note_items(pr: PullRequest, section: str) -> list[tuple[str, str]]:
    """`- 분류: 내용` 줄을 (분류, 내용) 목록으로 해석."""
    lines = [line for line in section.splitlines() if line.strip()]
    matches = [match for line in lines if (match := NOTE_RE.fullmatch(line))]
    if matches and len(matches) < len(lines):
        _warn(f"#{pr.number} 릴리즈 노트에서 분류 없는 {len(lines) - len(matches)}줄 제외")
    return [(match["category"], match["text"]) for match in matches]


def title_items(pr: PullRequest) -> list[tuple[str, str]]:
    """Conventional Commits 제목을 분류 항목으로 변환 (대상 밖 타입은 빈 목록)."""
    match = TYPE_RE.fullmatch(pr.title)
    category = TYPE_CATEGORY.get(match["type"].lower()) if match else None
    return [(category, match["text"])] if match and category else []


def pin_image_refs(text: str, repo: str, sha: str) -> str:
    """같은 저장소 docs/ui/changes/ 이미지 주소의 ref 를 병합 커밋으로 치환."""
    stop = r"\s()\"'<>|?#"
    return re.sub(
        rf"(https://github\.com/{re.escape(repo)}/(?:blob|raw)/)[^{stop}]+"
        rf"(/docs/ui/changes/[^{stop}]+\.(?:jpe?g|png|gif|webp))",
        rf"\g<1>{sha}\g<2>",
        text,
        flags=re.IGNORECASE,
    )


def comparison_block(pr: PullRequest, section: str, limit: int) -> tuple[str, int]:
    """화면 비교 절을 최대 limit 쌍까지 옮기고 제목에 PR 번호 표시."""
    lines: list[str] = []
    title_at = 0  # 지금 비교의 제목 줄 위치
    title_count = 0  # 그 제목 앞까지의 쌍 수
    count = 0
    titled = False
    for line in section.splitlines():
        title = BOLD_LINE_RE.fullmatch(line)
        if title:
            title_at, title_count = len(lines), count
            titled = titled or count == 0
            suffix = "" if f"(#{pr.number})" in title["title"] else f" (#{pr.number})"
            line = f"**{title['title']}{suffix}**"
        elif IMAGE_RE.search(line):
            if count == limit:
                if title_count == count:
                    lines = lines[:title_at]  # 그림 없이 남는 제목 제거
                break
            count += 1
        lines.append(line)
    if not count:
        return "", 0
    if not titled:
        match = TYPE_RE.fullmatch(pr.title)
        text = _escape_html(match["text"] if match else pr.title)
        lines[:0] = [f"**{text} (#{pr.number})**", ""]
    return "\n".join(lines).strip(), count


def _git(repo_dir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    ).stdout


def _scene_titles(repo_dir: Path, sha: str, path: str) -> dict[str, str]:
    """장면 제목. 읽지 못하면 장면 이름으로 대신하도록 빈 값."""
    try:
        titles = json.loads(_git(repo_dir, "show", f"{sha}:{path}"))
        return {str(name): " ".join(str(title).split()) for name, title in titles.items()}
    except (subprocess.SubprocessError, OSError, ValueError, AttributeError) as exc:
        _warn(f"장면 제목 조회 실패, 장면 이름으로 대체: {_reason(exc)}")
        return {}


def _scenes_at(root: Path, ref: str, folder: str) -> dict[str, list[tuple[str, str]]]:
    """ref 의 기준 화면 폴더에서 장면 이름별 (경로, blob sha) 목록."""
    listing = _git(root, "ls-tree", "-r", "-z", ref, "--", f"{folder}/")
    scenes: dict[str, list[tuple[str, str]]] = {}
    for entry in filter(None, listing.split("\0")):
        meta, _, path = entry.partition("\t")
        match = SCENE_FILE_RE.fullmatch(path.removeprefix(f"{folder}/"))
        if match:
            name = match["test"] or match["jpg"]
            scenes.setdefault(name, []).append((path, meta.split()[2]))
    return scenes


def _previous_scenes(root: Path, ref: str, folder: str) -> dict[str, list[tuple[str, str]]]:
    """이전 판의 기준 화면. 지금 위치에 없으면 그 판의 ue.toml 이 가리키던 옛 폴더에서 조회."""
    scenes = _scenes_at(root, ref, folder)
    if scenes:
        return scenes
    try:
        config = tomllib.loads(_git(root, "show", f"{ref}:{CONFIG_PATH}"))
        old = config["screens"]["baseline"]
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError):
        return {}
    return _scenes_at(root, ref, old) if isinstance(old, str) else {}


def screen_changes(repo: str, previous_tag: str, sha: str, source: ScreenSource) -> ScreenChanges:
    """이전 판과 이번 커밋 사이에 바뀐 기준 화면을 이전·이후로 정리."""
    root, baseline = source.repo_dir, source.settings["baseline"]

    def commit(ref: str) -> str:
        return _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip()

    after = commit(sha)
    before = commit(_compare_ref(previous_tag)) if previous_tag else ""
    new = _scenes_at(root, after, baseline)
    old = _previous_scenes(root, before, baseline) if before else {}
    if not old:
        return ScreenChanges([f"기준 화면 {len(new)}장 추가"], 0) if new else NO_SCREENS

    def blobs(files: list[tuple[str, str]]) -> list[str]:
        return [blob for _, blob in files]

    pictured = [
        (name, "M" if name in old else "A")
        for name in sorted(new)
        if name not in old or blobs(old[name]) != blobs(new[name])
    ]
    removed = sorted(old.keys() - new.keys())
    if not pictured and not removed:
        return NO_SCREENS

    titles = _scene_titles(root, after, source.settings["titles"])

    def label(name: str) -> str:
        return _escape_html(titles.get(name) or name)

    def image(alt: str, ref: str, path: str) -> str:
        return f"![{alt}](https://github.com/{repo}/blob/{ref}/{path}?raw=true)"

    blocks = []
    for name, status in pictured[:MAX_COMPARISONS]:
        if status == "M":
            header, cells = "| 이전 | 이후 |\n|---|---|", [image("이전", before, old[name][0][0])]
        else:
            header, cells = "| 이후 |\n|---|", []
        cells.append(image("이후", after, new[name][0][0]))
        suffix = "" if status == "M" else " (새 화면)"
        blocks.append(f"**{label(name)}{suffix}**\n\n{header}\n| {' | '.join(cells)} |")
    rest = [label(name) for name, _ in pictured[MAX_COMPARISONS:]]
    if rest:
        blocks.append(f"그 밖에 바뀐 화면: {', '.join(rest)}")
    if removed:
        blocks.append(f"없어진 화면: {', '.join(label(name) for name in removed)}")
    return ScreenChanges(blocks, min(len(pictured), MAX_COMPARISONS))


def _find_screens(
    repo: str, previous_tag: str, sha: str, source: ScreenSource | None
) -> ScreenChanges:
    """기준 화면 변화. 조회에 실패하면 나머지 본문만 발행."""
    if source is None:
        return NO_SCREENS
    try:
        return screen_changes(repo, previous_tag, sha, source)
    except (subprocess.SubprocessError, OSError, KeyError, ValueError) as exc:
        _warn(f"기준 화면 비교 실패, 화면 없이 발행: {_reason(exc)}")
        return NO_SCREENS


def render_changes(
    repo: str,
    prs: list[PullRequest],
    bodies: dict[int, str],
    *,
    titles_only: bool,
    screens: ScreenChanges = NO_SCREENS,
) -> str:
    """변경 내용·화면 비교·포함된 PR 절 생성."""
    grouped: dict[str, list[str]] = {category: [] for category in CATEGORIES}
    for pr in prs:
        items: list[tuple[str, str]] = []
        if not titles_only and pr.number in bodies:
            items = note_items(pr, extract_section(bodies[pr.number], "릴리즈 노트"))
            if not items:
                _warn(f"#{pr.number} 릴리즈 노트 절 없음, 커밋 제목으로 대체")
        for category, text in items or title_items(pr):
            suffix = "" if text.endswith(f"(#{pr.number})") else f" (#{pr.number})"
            grouped[category].append(f"- {_escape_html(text)}{suffix}")

    comparisons = list(screens.blocks)
    remaining = MAX_COMPARISONS - screens.shown
    for pr in prs:
        if not remaining:
            break
        section = extract_section(bodies.get(pr.number, ""), "화면 비교")
        block, count = comparison_block(pr, section, remaining)
        if block:
            comparisons.append(pin_image_refs(block, repo, pr.sha))
            remaining -= count

    parts: list[str] = []
    if any(grouped.values()):
        parts.append("## 변경 내용")
        parts += [f"### {name}\n" + "\n".join(rows) for name, rows in grouped.items() if rows]
    if comparisons:
        parts += ["## 화면 비교", *comparisons]
    if prs:
        rows = [f"- #{pr.number} {_escape_html(pr.title)} (`{pr.sha[:7]}`)" for pr in prs]
        parts.append("## 포함된 PR\n" + "\n".join(rows))
    return "\n\n".join(parts)


def console_download_url(console_url: str, bucket: str, key: str) -> str:
    """로그인한 브라우저에서 바로 받아지는 MinIO 콘솔 링크."""
    base = f"{console_url.rstrip('/')}/api/v1/buckets/{quote(bucket, safe='')}/objects/download"
    return f"{base}?prefix={quote(key, safe='')}"


def render_downloads(engine_version: str, assets: list[Asset], console_url: str = "") -> str:
    """다운로드 절 생성 (줄 형식은 ue_artifacts.py promote 가 해석)."""
    lines = [f"## 다운로드 (UE {engine_version})"]
    for asset in assets:
        lines.append(f"- **{asset.platform}**: [{asset.filename}]({asset.url})")
        lines.append(f"  - SHA256: `{asset.sha256}`")
    if console_url and assets:
        login = f"[MinIO 콘솔]({console_url.rstrip('/')})에 로그인한 뒤 링크를 다시 누르세요."
        lines.append(f"\n다운로드할 때 오류가 나오면 {login}")
    return "\n".join(lines)


def build_notes(
    repo: str,
    tag: str,
    previous_tag: str,
    sha: str,
    engine_version: str,
    assets: list[Asset],
    gh: GhRunner = _run_gh,
    screen_source: ScreenSource | None = None,
    console_url: str = "",
) -> str:
    """Release 본문 생성. 조회에 실패해도 다운로드 절은 항상 포함."""
    downloads = render_downloads(engine_version, assets, console_url) + "\n"
    try:
        prs = pull_requests(fetch_commits(repo, previous_tag, sha, gh))
        bodies = fetch_bodies(repo, prs[:MAX_PR_QUERIES], gh)
        screens = _find_screens(repo, previous_tag, sha, screen_source)
        compare = ""
        if previous_tag:
            refs = f"{_compare_ref(previous_tag)}...{_compare_ref(tag)}"
            compare = (
                f"이전 판과 비교: [{previous_tag}...{tag}](https://github.com/{repo}/compare/{refs})"
            )
        for titles_only in (False, True):
            if not titles_only and len(prs) > MAX_DETAILED_PRS:
                continue
            changes = render_changes(repo, prs, bodies, titles_only=titles_only, screens=screens)
            notes = "\n\n".join(part for part in (changes, compare, downloads) if part)
            if len(notes) <= MAX_BODY_CHARS:
                return notes
        _warn(f"본문 {MAX_BODY_CHARS}자 초과, 변경 내용 생략")
        return "\n\n".join(part for part in (compare, downloads) if part)
    except Exception as exc:  # noqa: BLE001 - 변경 내용 문제로 빌드 끝난 판의 발행 중단 방지
        _warn(f"변경 내용 생성 실패, 다운로드 절만 발행: {_reason(exc)}")
        return downloads


def _screens_argument(value: str) -> dict[str, Any]:
    screens = json.loads(value)
    if not isinstance(screens, dict) or not {"baseline", "titles"} <= set(screens):
        raise argparse.ArgumentTypeError("baseline·titles 가 있는 JSON 객체 필요")
    return screens


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="PR 본문의 릴리즈 노트·화면 비교를 모아 GitHub Release 본문 파일 생성 (발행 없음)",
        epilog=(
            "예: python3 scripts/ue_release_notes.py --repo E4-Unreal/project-test "
            "--tag v0.1.0.dev2-gbbbbbbb --previous-tag v0.1.0.dev1-gaaaaaaa --sha <커밋 sha> "
            "--engine-version 5.9 --asset Win64 Game.zip <sha256> https://... --output notes.md "
            "(gh 로그인 또는 GH_TOKEN 필요. 종료 코드: 0 성공, 1 파일 쓰기 실패, 2 사용법 오류)"
        ),
    )
    parser.add_argument("--repo", required=True, help="GitHub 저장소 (owner/name)")
    parser.add_argument("--tag", required=True, help="발행할 태그")
    parser.add_argument("--previous-tag", default="", help="이전 판 태그 (없으면 전체 이력)")
    parser.add_argument("--sha", required=True, help="발행할 커밋 sha")
    parser.add_argument("--engine-version", required=True, help="UE 버전 (예: 5.9)")
    parser.add_argument(
        "--asset",
        nargs=4,
        action="append",
        default=[],
        metavar=("PLATFORM", "FILE", "SHA256", "URL"),
        help="다운로드 파일 (반복 가능)",
    )
    parser.add_argument(
        "--console-url",
        type=str.strip,
        default="",
        help="MinIO 콘솔 주소. 있으면 URL 대신 콘솔 링크 사용 (--bucket·--key-prefix 필요)",
    )
    parser.add_argument("--bucket", default="", help="콘솔 링크의 S3 버킷 이름")
    parser.add_argument("--key-prefix", default="", help="콘솔 링크의 폴더 (<저장소>/<태그>)")
    parser.add_argument(
        "--screens",
        type=_screens_argument,
        help="ue_config.py 출력의 screens 객체 JSON (있으면 바뀐 기준 화면 포함)",
    )
    parser.add_argument(
        "--screens-repo",
        type=Path,
        default=Path("."),
        help="기준 화면을 찾을 전체 이력 체크아웃",
    )
    parser.add_argument("--output", type=Path, required=True, help="본문을 쓸 파일 경로")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    assets = [Asset(*values) for values in args.asset]
    if args.console_url:
        if not (args.bucket and args.key_prefix):
            parser.error("--console-url 에는 --bucket 과 --key-prefix 필요")
        assets = [
            asset._replace(
                url=console_download_url(
                    args.console_url, args.bucket, f"{args.key_prefix}/{asset.filename}"
                )
            )
            for asset in assets
        ]
    notes = build_notes(
        args.repo,
        args.tag,
        args.previous_tag,
        args.sha,
        args.engine_version,
        assets,
        screen_source=ScreenSource(args.screens_repo, args.screens) if args.screens else None,
        console_url=args.console_url,
    )
    try:
        args.output.write_bytes(notes.encode("utf-8"))
    except OSError as exc:
        print(f"::error title=ue_release_notes::본문 파일 쓰기 실패: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"output": str(args.output), "chars": len(notes)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
