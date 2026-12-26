"""workflows-unreal 보조 스크립트 단위 테스트."""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import zlib
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import ue_artifacts
import ue_changes
import ue_config
import ue_init_repo
import ue_inject_version
import ue_python_tests
import ue_release_notes
import ue_release_plan
import ue_screens
import ue_screens_cache
import ue_test_proof
import ue_test_report


class _FakePaginator:
    def __init__(self, objects: list[dict[str, Any]]) -> None:
        self._objects = objects

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict[str, Any]]:
        matched = [o for o in self._objects if o["Key"].startswith(Prefix)]
        return [{"Contents": matched}] if matched else [{}]


class _FakeS3:
    def __init__(self, objects: list[dict[str, Any]] | None = None) -> None:
        self.objects: list[dict[str, Any]] = list(objects or [])
        self.uploaded: list[dict[str, Any]] = []
        self.copied: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    def get_paginator(self, name: str) -> _FakePaginator:
        assert name == "list_objects_v2"
        return _FakePaginator(self.objects)

    def upload_file(
        self,
        filename: str,
        bucket: str,
        key: str,
        ExtraArgs: dict[str, Any] | None = None,
        Config: Any = None,
    ) -> None:
        self.uploaded.append(
            {"filename": filename, "bucket": bucket, "key": key, "extra": ExtraArgs}
        )
        size = Path(filename).stat().st_size
        self.objects.append({"Key": key, "Size": size})

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        for obj in self.objects:
            if obj["Key"] == Key:
                return {"Metadata": obj.get("Metadata", {})}
        raise FileNotFoundError(Key)

    def copy(
        self,
        copy_source: dict[str, str],
        bucket: str,
        key: str,
        ExtraArgs: dict[str, Any] | None = None,
        Config: Any = None,
    ) -> None:
        self.copied.append(
            {"source": copy_source, "bucket": bucket, "key": key, "extra": ExtraArgs}
        )
        self.objects.append({"Key": key, "Size": 100})

    def delete_objects(self, *, Bucket: str, Delete: dict[str, Any]) -> None:
        keys = {item["Key"] for item in Delete["Objects"]}
        self.deleted.extend(sorted(keys))
        self.objects = [o for o in self.objects if o["Key"] not in keys]


def test_ue_config_valid_and_defaults(tmp_path: Path) -> None:
    uproj = tmp_path / "Game" / "MyGame.uproject"
    uproj.parent.mkdir(parents=True)
    uproj.write_text('{"EngineAssociation": "5.9"}', encoding="utf-8")

    cfg_file = tmp_path / ".github" / "config" / "ue.toml"
    cfg_file.parent.mkdir(parents=True)
    cfg_file.write_text('uproject = "Game/MyGame.uproject"\n', encoding="utf-8")

    cfg = ue_config.load_config(tmp_path)
    assert cfg["project_name"] == "MyGame"
    assert cfg["test_filter"] == "MyGame."
    assert cfg["lfs"] is True
    assert cfg["ci_targets"] == ["Linux"]
    assert cfg["ci_run_tests"] is True
    assert cfg["release_targets"] == ["Win64", "Linux"]
    assert cfg["release_run_tests"] is True
    assert cfg["keep_dev"] == 5
    assert cfg["cache_enabled"] is True
    assert cfg["cache_ddc"] is True
    assert cfg["cache_ubt"] is True

    # --no-check-uproject 모드 (sparse-checkout 등)
    uproj.unlink()
    cfg_no_check = ue_config.load_config(tmp_path, check_uproject=False)
    assert cfg_no_check["project_name"] == "MyGame"
    with pytest.raises(ue_config.ConfigError, match="파일 없음"):
        ue_config.load_config(tmp_path, check_uproject=True)


@pytest.mark.parametrize(
    "raw,match",
    [
        ({}, "필수 항목 누락"),
        ({"uproject": "Bad.txt"}, "확장자"),
        ({"uproject": "A.uproject", "lfs": "yes"}, "lfs"),
        ({"uproject": "A.uproject", "unknown": 1}, "허용되지 않은 키"),
        ({"uproject": "A.uproject", "ci": {"targets": ["Mac"]}}, "허용되지 않은 타겟"),
        ({"uproject": "A.uproject", "ci": {"run_tests": "no"}}, "ci.run_tests"),
        ({"uproject": "A.uproject", "ci": {"skip_markers": "x"}}, "ci.skip_markers"),
        ({"uproject": "A.uproject", "ci": {"skip_markers": [""]}}, "ci.skip_markers"),
        ({"uproject": "A.uproject", "cache": {"ubt": []}}, "cache.ubt"),
        ({"uproject": "A.uproject", "cache": {"ubt": ["Mac"]}}, "cache.ubt"),
        ({"uproject": "A.uproject", "cache": {"ubt": "Linux"}}, "cache.ubt"),
        ({"uproject": "A.uproject", "release": {"run_tests": 1}}, "release.run_tests"),
        ({"uproject": "A.uproject", "release": {"keep_dev": 0}}, "양의 정수"),
        (
            {"uproject": "A.uproject", "release": {"configuration": "Debug"}},
            "configuration",
        ),
    ],
)
def test_ue_config_rejects_invalid(raw: dict[str, Any], match: str) -> None:
    with pytest.raises(ue_config.ConfigError, match=match):
        ue_config.parse_config(raw)


def test_ue_release_plan_modes() -> None:
    base = {
        "DEFAULT_BRANCH": "main",
        "DRY_RUN": "false",
        "SHA": "a" * 40,
        "NEXT": "0.2.0",
        "LABEL": "0.2.0.dev4-g1234567",
        "IS_RELEASE": "false",
    }

    dev = ue_release_plan.decide(
        base | {"EVENT": "push", "REF": "refs/heads/main"}, set()
    )
    assert dev["mode"] == "dev"
    assert dev["tag"] == "v0.2.0.dev4-g1234567"
    assert "reuse" not in dev
    assert "dev_label" not in dev

    dry = ue_release_plan.decide(
        base
        | {"EVENT": "workflow_dispatch", "REF": "refs/heads/main", "DRY_RUN": "true"},
        set(),
    )
    assert dry["mode"] == "dry"
    assert dry["tag"] == "v0.2.0"

    release_dispatch = ue_release_plan.decide(
        base | {"EVENT": "workflow_dispatch", "REF": "refs/heads/main"},
        set(),
    )
    assert release_dispatch["mode"] == "release"
    assert release_dispatch["create_tag"] == "true"

    tag_push = ue_release_plan.decide(
        base
        | {
            "EVENT": "push",
            "REF": "refs/tags/v0.2.0",
            "LABEL": "0.2.0",
            "IS_RELEASE": "true",
        },
        {"v0.2.0"},
    )
    assert tag_push["mode"] == "release"
    assert tag_push["create_tag"] == "false"


def test_ue_release_plan_workflow_guard() -> None:
    env = {
        "EVENT": "workflow_dispatch",
        "REF": "refs/heads/main",
        "DEFAULT_BRANCH": "main",
        "DRY_RUN": "false",
        "SHA": "b" * 40,
        "NEXT": "0.3.0",
        "LABEL": "0.3.0.dev1-gabcdef0",
        "IS_RELEASE": "false",
    }
    with pytest.raises(ue_release_plan.PlanError, match="수동 태그"):
        ue_release_plan.decide(env, set(), workflows_differ=True)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@invalid", *args],
        check=True,
        capture_output=True,
        timeout=30,
    )


def _commit(repo: Path, files: dict[str, str], tag: str = "") -> None:
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "c", "--no-gpg-sign")
    if tag:
        _git(repo, "tag", tag)


CODE = "Game/Source/A.cpp"
CODE_TEXT = "int main() { return 0; }\n" * 5


@pytest.mark.parametrize(
    ("tag", "files", "mode"),
    [
        pytest.param("v0.2.0.dev3-gaaaaaaa", {"docs/a.txt": "1"}, "none", id="docs"),
        pytest.param("v0.2.0", {".github/workflows/pr.yml": "1"}, "none", id="workflow"),
        pytest.param("dev-0.2.0.dev3-gaaaaaaa", {"Game/읽기.md": "1"}, "none", id="legacy-md"),
        pytest.param("v0.2.0", {"docs/a.md": "1", CODE: "2"}, "dev", id="mixed"),
        pytest.param("v0.2.0", {".github/config/ue.toml": "1"}, "dev", id="config"),
        pytest.param("v0.2.0", {"Game/docs/a.txt": "1"}, "dev", id="nested-docs"),
        pytest.param("", {"docs/a.md": "1"}, "dev", id="no-tag"),
        pytest.param("nightly", {"docs/a.md": "1"}, "dev", id="unrelated-tag"),
        pytest.param("v0.2.0", {}, "dev", id="rerun-of-tagged-commit"),
    ],
)
def test_ue_release_plan_docs_only_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tag: str,
    files: dict[str, str],
    mode: str,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {CODE: "old"}, "v0.1.0")
    _commit(tmp_path, {CODE: CODE_TEXT}, tag)
    if files:
        _commit(tmp_path, files)
    if tag in ("", "nightly"):
        _git(tmp_path, "tag", "-d", "v0.1.0")
    assert _plan_mode(tmp_path, monkeypatch, capsys) == mode


def test_ue_release_plan_rerun_of_tagged_docs_commit_still_deploys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {CODE: CODE_TEXT}, "v0.1.0")
    _commit(tmp_path, {"docs/a.md": "1"}, "v0.2.0.dev1-gaaaaaaa")
    assert _plan_mode(tmp_path, monkeypatch, capsys) == "dev"


def test_ue_release_plan_rename_into_docs_is_code_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {CODE: CODE_TEXT}, "v0.1.0")
    (tmp_path / "docs").mkdir()
    _git(tmp_path, "mv", CODE, "docs/A.cpp")
    _commit(tmp_path, {})
    assert _plan_mode(tmp_path, monkeypatch, capsys) == "dev"


@pytest.mark.parametrize(
    ("history", "overrides", "previous_tag"),
    [
        pytest.param(["v0.1.0", "v0.2.0.dev1-gaaaaaaa", ""], {}, "v0.2.0.dev1-gaaaaaaa", id="dev"),
        pytest.param(["v0.1.0", ""], {}, "v0.1.0", id="dev-after-release"),
        pytest.param(
            ["v0.1.0", "v0.2.0.dev1-gaaaaaaa", "v0.2.0.dev2-gbbbbbbb"],
            {},
            "v0.2.0.dev1-gaaaaaaa",
            id="rerun-skips-current-tag",
        ),
        pytest.param(
            ["v0.1.0", "v0.2.0.dev1-gaaaaaaa", ""],
            {"EVENT": "workflow_dispatch"},
            "v0.1.0",
            id="release-ignores-dev",
        ),
        pytest.param(
            ["v0.1.0", "v0.2.0.dev1-gaaaaaaa", "v0.2.0"],
            {"REF": "refs/tags/v0.2.0", "LABEL": "0.2.0", "IS_RELEASE": "true"},
            "v0.1.0",
            id="tag-push-skips-current-tag",
        ),
        pytest.param(
            ["v0.2.0.dev1-gaaaaaaa", ""], {"EVENT": "workflow_dispatch"}, "", id="first-release"
        ),
        pytest.param(["nightly", ""], {}, "", id="no-released-tag"),
    ],
)
def test_ue_release_plan_previous_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    history: list[str],
    overrides: dict[str, str],
    previous_tag: str,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    for index, tag in enumerate(history):
        _commit(tmp_path, {CODE: f"int v = {index};\n"}, tag)
    output = tmp_path / "out.txt"
    plan = _plan(tmp_path, monkeypatch, capsys, "--github-output", str(output), **overrides)
    assert plan["mode"] in ("dev", "release")
    assert plan["previous_tag"] == previous_tag
    assert f"previous_tag={previous_tag}" in output.read_text(encoding="utf-8").splitlines()


def _plan_mode(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
    return _plan(repo, monkeypatch, capsys)["mode"]


def _plan(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *extra: str,
    **overrides: str,
) -> dict[str, str]:
    env = {
        "EVENT": "push",
        "REF": "refs/heads/main",
        "DEFAULT_BRANCH": "main",
        "DRY_RUN": "false",
        "SHA": "HEAD",
        "NEXT": "0.3.0",
        "LABEL": "0.3.0.dev4-g1234567",
        "IS_RELEASE": "false",
    }
    for key, value in (env | overrides).items():
        monkeypatch.setenv(key, value)
    assert ue_release_plan.main(["--repo", str(repo), *extra]) == 0
    return dict(json.loads(capsys.readouterr().out))


def test_ue_release_plan_docs_only_keeps_manual_release() -> None:
    env = {
        "EVENT": "workflow_dispatch",
        "REF": "refs/heads/main",
        "DEFAULT_BRANCH": "main",
        "DRY_RUN": "false",
        "SHA": "b" * 40,
        "NEXT": "0.3.0",
        "LABEL": "0.3.0.dev1-gabcdef0",
        "IS_RELEASE": "false",
    }
    assert ue_release_plan.decide(env, set(), docs_only=True)["mode"] == "release"


NOTES_REPO = "E4-Unreal/game"
PREVIOUS = "v0.1.0.dev1-gaaaaaaa"
TAG = "v0.1.0.dev2-gbbbbbbb"
WIN_ASSET = ue_release_notes.Asset("Win64", "Game.zip", "a" * 64, "https://s3/Game.zip")
LINUX_ASSET = ue_release_notes.Asset("Linux", "Game.tar.gz", "b" * 64, "https://s3/Game.tar.gz")
DOWNLOADS = f"""## 다운로드 (UE 5.9)
- **Win64**: [Game.zip](https://s3/Game.zip)
  - SHA256: `{"a" * 64}`
- **Linux**: [Game.tar.gz](https://s3/Game.tar.gz)
  - SHA256: `{"b" * 64}`
"""
IMAGE = "https://github.com/E4-Unreal/game/blob/{ref}/docs/ui/changes/panel/{name}.jpg?raw=true"


class _FakeGitHub:
    """커밋 비교·목록·PR 조회만 답하는 gh 대역 (commits 는 오래된 순)."""

    def __init__(self, commits: list[str], bodies: dict[int, str | None] | None = None) -> None:
        self.commits = [
            {"sha": f"{index:040x}", "commit": {"message": message}}
            for index, message in enumerate(commits, start=1)
        ]
        self.bodies = bodies or {}
        self.calls: list[str] = []

    def __call__(self, args: list[str]) -> str:
        assert args[0] == "api"
        self.calls.append(args[1])
        path, _, query = args[1].removeprefix(f"repos/{NOTES_REPO}/").partition("?")
        if path.startswith("pulls/"):
            number = int(path.removeprefix("pulls/"))
            if number not in self.bodies:
                raise subprocess.CalledProcessError(1, "gh", stderr="HTTP 403")
            return json.dumps({"body": self.bodies[number]})
        params = dict(item.split("=") for item in query.split("&"))
        size, page = int(params["per_page"]), int(params["page"])
        window = slice((page - 1) * size, page * size)
        if path == "commits":
            assert params["sha"] == "HEADSHA"
            return json.dumps(self.commits[::-1][window])
        assert path == "compare/aaaaaaa...HEADSHA"  # 개발판 태그는 정리 때 삭제
        return json.dumps({"total_commits": len(self.commits), "commits": self.commits[window]})


def _notes(gh: Any, previous_tag: str = PREVIOUS) -> str:
    return ue_release_notes.build_notes(
        NOTES_REPO, TAG, previous_tag, "HEADSHA", "5.9", [WIN_ASSET, LINUX_ASSET], gh
    )


def test_ue_release_notes_full_page() -> None:
    first = """## 왜
- 추가: 다른 절의 줄

## 릴리즈 노트
<!-- 양식 안내
- 추가: 양식 예시
-->
- 추가: 목록 유지
- **수정**： 버튼 크기

## 화면 비교
**목록이 남음**

| 이전 | 이후 |
|---|---|
| ![이전](BEFORE) | ![이후](AFTER) |

<sub>같은 조건: 한국어</sub>

## 검증
- 제거: 다른 절의 줄
""".replace("BEFORE", IMAGE.format(ref="feat/panel", name="a_before")).replace(
        "AFTER", IMAGE.format(ref="c" * 40, name="a_after")
    )
    gh = _FakeGitHub(
        ["feat(ui): 패널 (#7)", "직접 올린 커밋", "perf: 계산 간격 확대 (#8)\n\n본문 (#99)"],
        {7: first.replace("\n", "\r\n"), 8: "## 릴리즈 노트\n- 개선: 계산 속도\n- 제거: 옛 설정"},
    )
    sha = f"{1:040x}"
    assert _notes(gh) == f"""## 변경 내용

### 추가
- 목록 유지 (#7)

### 개선
- 계산 속도 (#8)

### 수정
- 버튼 크기 (#7)

### 제거
- 옛 설정 (#8)

## 화면 비교

**목록이 남음 (#7)**

| 이전 | 이후 |
|---|---|
| ![이전]({IMAGE.format(ref=sha, name="a_before")}) | ![이후]({IMAGE.format(ref=sha, name="a_after")}) |

<sub>같은 조건: 한국어</sub>

## 포함된 PR
- #8 perf: 계산 간격 확대 (`0000000`)
- #7 feat(ui): 패널 (`0000000`)

이전 판과 비교: [{PREVIOUS}...{TAG}](https://github.com/{NOTES_REPO}/compare/aaaaaaa...bbbbbbb)

{DOWNLOADS}"""


@pytest.mark.parametrize(
    ("title", "category"),
    [
        ("feat(ui)!: 항목", "추가"),
        ("fix: 항목", "수정"),
        ("perf: 항목", "개선"),
        ("refactor(core): 항목", "개선"),
        ("docs: 항목", ""),
        ("제목뿐인 PR", ""),
    ],
)
@pytest.mark.parametrize(
    "body",
    [
        None,
        "## 왜\n설명",
        "## 릴리즈 노트\n<!--\n- 제거: 예시\n-->\n## 검증",
        "## 릴리즈 노트\n```markdown\n- 제거: 예시\n```\n",
        "```markdown\n## 릴리즈 노트\n- 제거: 예시\n```\n",
        "<!-- 닫지 않은 주석\n## 릴리즈 노트\n- 제거: 예시\n",
    ],
    ids=["null", "no-section", "comment", "fence", "section-in-fence", "open-comment"],
)
def test_ue_release_notes_title_fallback(
    capsys: pytest.CaptureFixture[str], title: str, category: str, body: str | None
) -> None:
    notes = _notes(_FakeGitHub([f"{title} (#3)"], {3: body}))
    assert "예시" not in notes
    assert f"- #3 {title} (`0000000`)" in notes
    assert ("## 변경 내용" in notes) == bool(category)
    if category:
        assert f"### {category}\n- 항목 (#3)\n" in notes
    assert "::warning" in capsys.readouterr().err


def test_ue_release_notes_inline_code_is_not_comment() -> None:
    body = "`<!--` 처리\n\n## 릴리즈 노트\n- 수정: `<!--` 표시와 <details> 태그\n"
    notes = _notes(_FakeGitHub(["fix: <!-- 표시 (#3)"], {3: body}))
    assert "- `<!--` 표시와 &lt;details> 태그 (#3)" in notes
    assert "- #3 fix: &lt;!-- 표시" in notes


def test_ue_release_notes_pr_forbidden_uses_title(capsys: pytest.CaptureFixture[str]) -> None:
    notes = _notes(_FakeGitHub(["feat: 새 기능 (#4)", "fix: 오류 (#5)"], {5: "## 릴리즈 노트\n- 수정: 설명"}))
    assert "### 추가\n- 새 기능 (#4)" in notes
    assert "### 수정\n- 설명 (#5)" in notes
    assert notes.endswith(DOWNLOADS)
    assert "HTTP 403" in capsys.readouterr().err


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(1, "gh", stderr="HTTP 404\n::error::x"),
        subprocess.TimeoutExpired("gh", 20),
        FileNotFoundError("gh"),
    ],
    ids=["http", "timeout", "no-gh"],
)
def test_ue_release_notes_commit_failure_keeps_downloads(
    capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    def broken(args: list[str]) -> str:
        raise error

    assert _notes(broken) == DOWNLOADS
    err = capsys.readouterr().err
    assert err.startswith("::warning") and err.count("\n") == 1


def test_ue_release_notes_malformed_response_keeps_downloads() -> None:
    assert _notes(lambda args: "{}") == DOWNLOADS
    assert _notes(lambda args: "not json") == DOWNLOADS


def test_ue_release_notes_reads_all_compare_pages() -> None:
    gh = _FakeGitHub(["feat: 처음 (#1)", *["chore: 직접"] * 249, "fix: 마지막 (#2)"], {1: "", 2: ""})
    notes = _notes(gh)
    assert "- 처음 (#1)" in notes
    assert "- 마지막 (#2)" in notes
    assert sum("compare/" in call for call in gh.calls) == 3


def test_ue_release_notes_compare_keeps_release_tags() -> None:
    assert ue_release_notes._compare_ref("v0.2.0") == "v0.2.0"
    assert ue_release_notes._compare_ref("dev-0.2.0.dev3-gabc1234") == "abc1234"


def test_ue_release_notes_first_release_lists_titles_only() -> None:
    count = 131
    section = "## 릴리즈 노트\n- 제거: 자세한 설명\n## 화면 비교\n**비교**\n\n| 이후 |\n|---|\n| ![이후](x.jpg) |\n"
    gh = _FakeGitHub(
        [f"feat: 기능{number} (#{number})" for number in range(1, count + 1)],
        dict.fromkeys(range(1, count + 1), section),
    )
    notes = _notes(gh, previous_tag="")
    assert "자세한 설명" not in notes
    assert notes.count("- 기능") == count
    assert "- 기능1 (#1)" in notes
    assert "이전 판과 비교" not in notes
    # 최근 PR 부터 10쌍
    assert notes.count("![이후]") == 10
    assert "**비교 (#131)**" in notes
    assert "**비교 (#122)**" in notes
    assert "**비교 (#121)**" not in notes


@pytest.mark.parametrize(("count", "detailed"), [(30, True), (31, False)])
def test_ue_release_notes_detail_limit(count: int, detailed: bool) -> None:
    numbers = range(1, count + 1)
    gh = _FakeGitHub(
        [f"feat: 기능{n} (#{n})" for n in numbers],
        dict.fromkeys(numbers, "## 릴리즈 노트\n- 추가: 자세한 설명"),
    )
    assert ("자세한 설명" in _notes(gh)) == detailed


def test_ue_release_notes_comparison_limit_within_pr() -> None:
    rows = "\n\n".join(f"**장면{n}**\n\n| 이후 |\n|---|\n| ![이후]({n}.jpg) |" for n in range(1, 13))
    notes = _notes(_FakeGitHub(["feat: 화면 (#1)"], {1: f"## 화면 비교\n{rows}"}))
    assert notes.count("![이후]") == 10
    assert "**장면10 (#1)**" in notes
    assert "장면11" not in notes


def test_ue_release_notes_comparison_needs_image_and_gets_title() -> None:
    gh = _FakeGitHub(
        ["fix: 계산 (#1)", "feat: 화면 (#2)"],
        {1: "## 화면 비교\n해당 없음", 2: "## 화면 비교\n![이후](a.jpg)"},
    )
    notes = _notes(gh)
    assert "해당 없음" not in notes
    assert "## 화면 비교\n\n**화면 (#2)**\n\n![이후](a.jpg)\n" in notes


@pytest.mark.parametrize(
    ("url", "pinned"),
    [
        (IMAGE.format(ref="feat/a/b", name="x"), True),
        (IMAGE.format(ref="feat/docs/ui/changes/a", name="x"), True),
        ("https://github.com/e4-unreal/Game/blob/main/docs/ui/changes/x.png", True),
        ("https://github.com/E4-Unreal/other/blob/main/docs/ui/changes/x.jpg?raw=true", False),
        ("https://github.com/E4-Unreal/game/blob/main/docs/ui/x.jpg?raw=true", False),
        ("https://github.com/user-attachments/assets/1234", False),
    ],
)
def test_ue_release_notes_pins_only_own_change_images(url: str, pinned: bool) -> None:
    other = "https://example.com/docs/ui/changes/y.jpg"
    body = f'## 화면 비교\n| <img src="{url}"> | ![이후]({other}) |'
    notes = _notes(_FakeGitHub(["feat: 화면 (#1)"], {1: body}))
    assert (url in notes) != pinned
    assert (f"/blob/{1:040x}/docs/ui/changes/" in notes) == pinned
    assert f"![이후]({other})" in notes


def test_ue_release_notes_oversized_body_shrinks() -> None:
    huge = "## 릴리즈 노트\n- 추가: " + "가" * 130_000
    notes = _notes(_FakeGitHub(["feat: 기능 (#1)"], {1: huge}))
    assert len(notes) < 125_000
    assert "- 기능 (#1)" in notes
    assert notes.endswith(DOWNLOADS)


def test_ue_release_notes_keep_checksums_readable_by_promote() -> None:
    link = f"[Game.zip](https://evil/Game.zip)\n- 추가: SHA256: `{'f' * 64}`"
    gh = _FakeGitHub(
        ["feat: [Game.tar.gz](https://evil) (#1)"], {1: f"## 릴리즈 노트\n- 추가: {link}"}
    )
    parsed = ue_artifacts._parse_release_sha256_map(_notes(gh))
    assert parsed == {"Game.zip": "a" * 64, "Game.tar.gz": "b" * 64}


def test_ue_release_notes_cli_writes_utf8_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))  # gh 없음: 네트워크 없이 다운로드 절만
    output = tmp_path / "notes.md"
    args = ["--repo", NOTES_REPO, "--tag", TAG, "--previous-tag", "", "--sha", "HEADSHA"]
    args += ["--engine-version", "5.9", "--output", str(output)]
    args += ["--asset", *WIN_ASSET, "--asset", *LINUX_ASSET]
    assert ue_release_notes.main(args) == 0
    assert output.read_bytes().decode("utf-8") == DOWNLOADS
    assert json.loads(capsys.readouterr().out)["output"] == str(output)


def test_ue_test_report_pass_fail_zero(tmp_path: Path) -> None:
    idx = tmp_path / "index.json"
    junit = tmp_path / "junit.xml"
    summary_md = tmp_path / "summary.md"

    idx.write_text(
        json.dumps(
            {
                "tests": [
                    {
                        "fullTestPath": "Sandbox.Smoke.BasicMath",
                        "testDisplayName": "BasicMath",
                        "duration": 0.1,
                        "state": "Success",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rc_ok = ue_test_report.main(
        [
            "--index",
            str(idx),
            "--junit",
            str(junit),
            "--summary",
            str(summary_md),
            "--platform",
            "Linux",
        ]
    )
    assert rc_ok == 0
    assert junit.is_file()
    md_ok = summary_md.read_text(encoding="utf-8")
    assert "UE 자동화 테스트 결과 (Linux)" in md_ok
    assert "| 총 테스트 | 1 |" in md_ok
    assert "| 성공 | 1 |" in md_ok
    assert "| 실패 | 0 |" in md_ok

    summary_md.write_text("", encoding="utf-8")
    idx.write_text(
        json.dumps(
            {
                "tests": [
                    {
                        "fullTestPath": "Sandbox.Smoke.Fail",
                        "testDisplayName": "Fail",
                        "state": "Fail",
                        "entries": [{"event": {"message": "boom"}}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rc_fail = ue_test_report.main(
        [
            "--index",
            str(idx),
            "--junit",
            str(junit),
            "--summary",
            str(summary_md),
            "--platform",
            "Win64",
        ]
    )
    assert rc_fail == 1
    md_fail = summary_md.read_text(encoding="utf-8")
    assert "| 실패 | 1 |" in md_fail
    assert "Sandbox.Smoke.Fail" in md_fail
    assert "boom" in md_fail

    summary_md.write_text("", encoding="utf-8")
    idx.write_text(json.dumps({"tests": []}), encoding="utf-8")
    rc_zero = ue_test_report.main(
        ["--index", str(idx), "--junit", str(junit), "--summary", str(summary_md)]
    )
    assert rc_zero == 1
    assert "0건" in summary_md.read_text(encoding="utf-8")


def _report_item(name: str, state: str, *events: tuple[str, str]) -> dict[str, Any]:
    entries = [{"event": {"type": kind, "message": text}} for kind, text in events]
    return {"fullTestPath": name, "testDisplayName": name, "state": state, "entries": entries}


SKIP_REPORT = [
    _report_item("P.Pass", "Success", ("Info", "값 1")),
    _report_item("P.NoGpu", "Success", ("Info", "준비"), ("Info", "건너뜀(GPU 없음): 어댑터 없음")),
    _report_item("P.Long", "Success", ("Info", "건너뜀(긴 실행): 짧은 판만 실행")),
    _report_item("P.Middle", "Success", ("Info", "참고: 건너뜀(GPU 없음) 문구가 중간")),
    _report_item("P.Warn", "Success", ("Warning", "건너뜀(GPU 없음)")),
    _report_item("P.Fail", "Fail", ("Info", "건너뜀(GPU 없음)"), ("Error", "boom")),
]


def _run_report(
    tmp_path: Path, tests: list[dict[str, Any]], *extra: str
) -> tuple[int, ET.Element, str]:
    idx, junit, md = tmp_path / "index.json", tmp_path / "junit.xml", tmp_path / "summary.md"
    idx.write_text(json.dumps({"tests": tests}), encoding="utf-8")
    rc = ue_test_report.main(
        ["--index", str(idx), "--junit", str(junit), "--summary", str(md), *extra]
    )
    return rc, ET.parse(junit).getroot()[0], md.read_text(encoding="utf-8")


def test_ue_test_report_counts_skip_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CONFIG_JSON", json.dumps({"skip_markers": ["건너뜀(GPU 없음)"]}))
    rc, suite, md = _run_report(tmp_path, SKIP_REPORT)
    assert rc == 1
    assert json.loads(capsys.readouterr().out)["skipped"] == 1
    assert (suite.get("tests"), suite.get("failures"), suite.get("skipped")) == ("6", "1", "1")
    assert [tc.get("name") for tc in suite if tc.find("skipped") is not None] == ["P.NoGpu"]
    assert [tc.get("name") for tc in suite if tc.find("failure") is not None] == ["P.Fail"]
    assert "| 성공 | 4 |" in md
    assert "| 건너뜀 | 1 |" in md
    assert "- `P.NoGpu` — `건너뜀(GPU 없음): 어댑터 없음`" in md


def test_ue_test_report_zero_skips_still_reported(tmp_path: Path) -> None:
    config = json.dumps({"skip_markers": ["건너뜀(GPU 없음)"]})
    rc, suite, md = _run_report(tmp_path, SKIP_REPORT[:1], "--config-json", config)
    assert rc == 0
    assert suite.get("skipped") == "0"
    assert "| 건너뜀 | 0 |" in md


@pytest.mark.parametrize("config", ["", "{}", '{"skip_markers": []}'])
def test_ue_test_report_without_markers_unchanged(tmp_path: Path, config: str) -> None:
    rc, suite, md = _run_report(tmp_path, SKIP_REPORT[:5], "--config-json", config)
    assert rc == 0
    assert suite.get("skipped") is None
    assert suite.find(".//skipped") is None
    assert "| 성공 | 5 |" in md
    assert "건너뜀" not in md


def test_ue_config_skip_markers() -> None:
    assert ue_config.parse_config({"uproject": "A.uproject"})["skip_markers"] == []
    raw = {"uproject": "A.uproject", "ci": {"skip_markers": ["건너뜀(GPU 없음)"]}}
    assert ue_config.parse_config(raw)["skip_markers"] == ["건너뜀(GPU 없음)"]


@pytest.mark.parametrize(
    "cache,linux,win64,legacy",
    [
        ({}, True, True, True),
        ({"ubt": True}, True, True, True),
        ({"ubt": False}, False, False, False),
        ({"ubt": ["Linux"]}, True, False, False),
        ({"ubt": ["Win64"]}, False, True, False),
        ({"ubt": ["Win64", "Linux"]}, True, True, True),
        ({"enabled": False, "ubt": ["Linux"]}, False, False, False),
    ],
)
def test_ue_config_ubt_per_target(
    cache: dict[str, Any], linux: bool, win64: bool, legacy: bool
) -> None:
    cfg = ue_config.parse_config({"uproject": "A.uproject", "cache": cache})
    assert (cfg["cache_ubt_linux"], cfg["cache_ubt_win64"]) == (linux, win64)
    assert cfg["cache_ubt"] is legacy


PROOF_KEY = {
    "platform": "Linux",
    "tree": "a" * 40,
    "image-id": "sha256:" + "b" * 64,
    "test-filter": "MyGame.",
    "workflow-sha": "c" * 40,
}
PROOF_URL = "https://github.com/E4-Unreal/game/actions/runs/1"


def _proof(command: str, root: Path, *extra: str, repo: str = "E4-Unreal/game", **key: str) -> int:
    fields = PROOF_KEY | {name.replace("_", "-"): value for name, value in key.items()}
    args = [f"--{name}={value}" for name, value in fields.items()]
    return ue_test_proof.main([command, "--root", str(root), "--repo", repo, *args, *extra])


def _record(root: Path, **key: str) -> int:
    return _proof("record", root, "--run-url", PROOF_URL, **key)


def _hit(
    root: Path,
    capsys: pytest.CaptureFixture[str],
    *extra: str,
    repo: str = "E4-Unreal/game",
    **key: str,
) -> bool:
    capsys.readouterr()
    assert _proof("check", root, *extra, repo=repo, **key) == 0
    return json.loads(capsys.readouterr().out)["hit"]


def _proof_file(root: Path) -> Path:
    (found,) = (p for p in root.rglob("*") if p.is_file())
    return found


def test_ue_test_proof_record_then_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _hit(tmp_path, capsys) is False
    assert _record(tmp_path) == 0
    assert _proof_file(tmp_path).parent == tmp_path / "proof" / "E4-Unreal" / "game"

    out, md = tmp_path / "out.txt", tmp_path / "summary.md"
    assert _hit(tmp_path, capsys, "--github-output", str(out), "--summary", str(md)) is True
    assert out.read_text(encoding="utf-8").splitlines() == ["hit=true", f"run_url={PROOF_URL}"]
    assert PROOF_URL in md.read_text(encoding="utf-8")


def test_ue_test_proof_miss_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out, md = tmp_path / "out.txt", tmp_path / "summary.md"
    assert _hit(tmp_path, capsys, "--github-output", str(out), "--summary", str(md)) is False
    assert out.read_text(encoding="utf-8").splitlines() == ["hit=false", "run_url="]
    assert not md.exists()


@pytest.mark.parametrize(
    "changed",
    [
        {"platform": "Win64"},
        {"tree": "d" * 40},
        {"image_id": "sha256:" + "d" * 64},
        {"test_filter": "Other."},
        {"workflow_sha": "d" * 40},
        {"repo": "E4-Unreal/other"},
    ],
)
def test_ue_test_proof_any_key_change_misses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], changed: dict[str, str]
) -> None:
    assert _record(tmp_path) == 0
    assert _hit(tmp_path, capsys, **changed) is False


def test_ue_test_proof_clean_cache_ignores_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _record(tmp_path) == 0
    assert _hit(tmp_path, capsys, "--clean-cache", "true") is False
    assert _hit(tmp_path, capsys, "--clean-cache", "false") is True


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"\xff\xfe",
        b"not a url\n",
        b"https://a.b/c\nhttps://d.e/f\n",
        b"https://a.b/) [x](y\n",
    ],
)
def test_ue_test_proof_corrupt_record_misses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes
) -> None:
    assert _record(tmp_path) == 0
    _proof_file(tmp_path).write_bytes(content)
    assert _hit(tmp_path, capsys) is False


def test_ue_test_proof_expiry_and_cleanup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _record(tmp_path) == 0
    old = _proof_file(tmp_path)
    day = 24 * 3600
    os.utime(old, (time.time() - 29 * day,) * 2)
    assert _hit(tmp_path, capsys) is True
    os.utime(old, (time.time() - 31 * day,) * 2)
    assert _hit(tmp_path, capsys) is False

    assert _record(tmp_path, tree="e" * 40) == 0
    assert not old.exists()
    assert _hit(tmp_path, capsys, tree="e" * 40) is True


def test_ue_test_proof_record_failure_is_only_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing"
    assert _record(missing) == 0
    assert not missing.exists()
    assert "::warning" in capsys.readouterr().err

    (tmp_path / "proof").write_text("폴더 자리를 막은 파일", encoding="utf-8")
    assert _record(tmp_path) == 0
    assert "::warning" in capsys.readouterr().err
    assert _hit(tmp_path, capsys) is False


@pytest.mark.parametrize(
    "bad",
    [{"tree": ""}, {"image_id": ""}, {"workflow_sha": "v1"}, {"repo": "../x"}, {"repo": "a/.."}],
)
def test_ue_test_proof_rejects_bad_input(tmp_path: Path, bad: dict[str, str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _proof("check", tmp_path, **bad)
    assert exc.value.code == 2


def test_ue_artifacts_prune_numeric_order_and_protection() -> None:
    releases = [
        {
            "tagName": "v0.1.0",
            "isPrerelease": False,
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "tagName": "0.2.0.dev2-g2222222",
            "isPrerelease": True,
            "createdAt": "2026-12-02T00:00:00Z",
        },
        {
            "tagName": "v0.2.0.dev9-g9999999",
            "isPrerelease": True,
            "createdAt": "2026-12-09T00:00:00Z",
        },
        {
            "tagName": "v0.2.0.dev10-gaaaaaaa",
            "isPrerelease": True,
            "createdAt": "2026-12-10T00:00:00Z",
        },
        {
            "tagName": "dev-0.2.0.dev3-g3333333",
            "isPrerelease": True,
            "createdAt": "2026-12-03T00:00:00Z",
        },
        {
            "tagName": "0.2.0.dev8-g8888888",
            "isPrerelease": True,
            "createdAt": "2026-12-08T00:00:00Z",
        },
        {
            "tagName": "v0.2.0.dev7-g7777777",
            "isPrerelease": True,
            "createdAt": "2026-12-07T00:00:00Z",
        },
    ]
    targets = ue_artifacts.select_prune_targets(releases, keep=5)
    assert [t["tagName"] for t in targets] == ["0.2.0.dev2-g2222222"]
    assert ue_artifacts.parse_dev_sort_key("v0.2.0") is None
    assert (
        ue_artifacts.strip_dev_prefix("v0.2.0.dev9-g9999999") == "v0.2.0.dev9-g9999999"
    )
    assert (
        ue_artifacts.strip_dev_prefix("dev-0.2.0.dev3-g3333333")
        == "0.2.0.dev3-g3333333"
    )


def test_ue_artifacts_upload_promote_prune(tmp_path: Path) -> None:
    archive = tmp_path / "Sandbox-Win64-Shipping-0.2.0.dev4-g1234567.zip"
    archive.write_bytes(b"ue-binary-data")
    out_file = tmp_path / "gh_out.txt"
    s3 = _FakeS3()

    up = ue_artifacts.cmd_upload(
        Namespace(
            file=archive,
            repo_name="repo",
            label="0.2.0.dev4-g1234567",
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=out_file,
        ),
        s3=s3,
    )
    assert up["ok"] is True
    assert len(s3.uploaded) == 1

    def fake_gh(args: list[str]) -> str:
        if args[:2] == ["release", "view"]:
            return json.dumps(
                {
                    "tagName": "0.2.0.dev4-g1234567",
                    "targetCommitish": "1234567" + "0" * 33,
                    "body": f"- **Win64**: [{archive.name}](https://example.invalid/{archive.name})\n  - SHA256: `{up['sha256']}`",
                }
            )
        if args[:2] == ["release", "list"]:
            return json.dumps(
                [
                    {
                        "tagName": "0.2.0.dev4-g1234567",
                        "isPrerelease": True,
                        "createdAt": "2026-12-04T00:00:00Z",
                    },
                    {
                        "tagName": "0.2.0.dev1-g0000001",
                        "isPrerelease": True,
                        "createdAt": "2026-12-01T00:00:00Z",
                    },
                ]
            )
        return ""

    pr = ue_artifacts.cmd_promote(
        Namespace(
            repo="org/repo",
            repo_name="repo",
            dev_label="0.2.0.dev4-g1234567",
            release_tag="v0.2.0",
            expected_sha="1234567" + "0" * 33,
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=None,
        ),
        s3=s3,
        gh_runner=fake_gh,
    )
    assert pr["win_file"] == "Sandbox-Win64-Shipping-v0.2.0.zip"
    assert pr["win_sha"] == up["sha256"]

    s3.objects.append({"Key": "repo/0.2.0.dev1-g0000001/old.zip", "Size": 50})
    dry = ue_artifacts.cmd_prune(
        Namespace(
            repo="org/repo",
            repo_name="repo",
            endpoint="https://example.invalid",
            bucket="unreal",
            keep=1,
            dry_run=True,
        ),
        s3=s3,
        gh_runner=fake_gh,
    )
    assert dry["delete_count"] == 1
    assert dry["reclaimed_bytes"] == 50
    assert s3.deleted == []

    real = ue_artifacts.cmd_prune(
        Namespace(
            repo="org/repo",
            repo_name="repo",
            endpoint="https://example.invalid",
            bucket="unreal",
            keep=1,
            dry_run=False,
        ),
        s3=s3,
        gh_runner=fake_gh,
    )
    assert real["delete_count"] == 1
    assert s3.deleted == ["repo/0.2.0.dev1-g0000001/old.zip"]


def test_ue_artifacts_prepare_archive_dir(tmp_path: Path) -> None:
    win_archive = tmp_path / "win_archive"
    win_dir = win_archive / "Windows"
    win_dir.mkdir(parents=True)
    (win_dir / "DigitalTwin.exe").write_bytes(b"exe")

    win_stem = "DigitalTwin-Win64-Shipping-v0.1.0.dev343-g4368213"
    res_win = ue_artifacts.prepare_archive_dir(win_archive, win_stem)
    assert res_win["ok"] is True
    assert res_win["action"] == "renamed"
    assert res_win["folder_name"] == win_stem
    assert (win_archive / win_stem / "DigitalTwin.exe").read_bytes() == b"exe"

    # 멱등성 확인
    res_same = ue_artifacts.prepare_archive_dir(win_archive, win_stem)
    assert res_same["action"] == "unchanged"

    # Linux 단일 폴더 리네임
    linux_archive = tmp_path / "linux_archive"
    linux_dir = linux_archive / "Linux"
    linux_dir.mkdir(parents=True)
    (linux_dir / "DigitalTwin.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    linux_stem = "DigitalTwin-Linux-Shipping-v0.1.0"
    assert (
        ue_artifacts.main(
            [
                "prepare-dir",
                "--archive-dir",
                str(linux_archive),
                "--folder-name",
                linux_stem,
            ]
        )
        == 0
    )
    assert (linux_archive / linux_stem / "DigitalTwin.sh").is_file()

    # 다중 항목 감싸기
    multi_archive = tmp_path / "multi_archive"
    (multi_archive / "Engine").mkdir(parents=True)
    (multi_archive / "README.txt").write_text("info", encoding="utf-8")
    res_wrap = ue_artifacts.prepare_archive_dir(multi_archive, win_stem)
    assert res_wrap["action"] == "wrapped"
    assert (multi_archive / win_stem / "Engine").is_dir()
    assert (multi_archive / win_stem / "README.txt").is_file()

    # 빈 디렉토리·미존재 경로·잘못된 폴더명 검증
    empty_archive = tmp_path / "empty_archive"
    empty_archive.mkdir()
    with pytest.raises(ValueError, match="비어"):
        ue_artifacts.prepare_archive_dir(empty_archive, win_stem)
    with pytest.raises(FileNotFoundError, match="없음"):
        ue_artifacts.prepare_archive_dir(tmp_path / "missing", win_stem)
    for bad in ("", "   ", ".", "..", "a/b", "a\\b", "a\nb"):
        with pytest.raises(ValueError, match="폴더명 검증 실패"):
            ue_artifacts.prepare_archive_dir(win_archive, bad)


def test_ue_inject_version_cases(tmp_path: Path) -> None:
    uproj = tmp_path / "Sandbox" / "Sandbox.uproject"
    uproj.parent.mkdir(parents=True)
    uproj.write_text('{"EngineAssociation": "5.9"}', encoding="utf-8")
    ini_path = tmp_path / "Sandbox" / "Config" / "DefaultGame.ini"

    created = ue_inject_version.inject_version(uproj, "0.2.0.dev1-g1111111")
    assert created["action"] == "created"
    assert created["ok"] is True
    assert "ProjectVersion=0.2.0.dev1-g1111111" in ini_path.read_text(encoding="utf-8")

    # 다른 섹션과 +Array= 중복 키 보존 확인 (섹션 미존재)
    ini_path.write_text(
        "[/Script/UnrealEd.ProjectPackagingSettings]\n"
        '+MapsToCook=(FilePath="/Game/A")\n'
        '+MapsToCook=(FilePath="/Game/B")\n',
        encoding="utf-8",
    )
    inserted_sec = ue_inject_version.inject_version(uproj, "0.2.0.dev2-g2222222")
    assert inserted_sec["action"] == "inserted"
    text_sec = ini_path.read_text(encoding="utf-8")
    assert '+MapsToCook=(FilePath="/Game/A")' in text_sec
    assert '+MapsToCook=(FilePath="/Game/B")' in text_sec
    assert "ProjectVersion=0.2.0.dev2-g2222222" in text_sec

    # 섹션 존재, ProjectVersion 키 미존재
    ini_path.write_text(
        "[/Script/EngineSettings.GeneralProjectSettings]\n"
        "ProjectName=Sandbox\n\n"
        "[/Script/Other.Settings]\n"
        "Flag=true\n",
        encoding="utf-8",
    )
    inserted_key = ue_inject_version.inject_version(uproj, "v0.2.0")
    assert inserted_key["action"] == "inserted"
    text_key = ini_path.read_text(encoding="utf-8")
    assert "ProjectName=Sandbox\nProjectVersion=v0.2.0\n" in text_key
    assert "[/Script/Other.Settings]\nFlag=true\n" in text_key

    # 기존 ProjectVersion 갱신 + dry-run 미변경 확인
    dry = ue_inject_version.inject_version(uproj, "v9.9.9", dry_run=True)
    assert dry["action"] == "updated"
    assert "ProjectVersion=v0.2.0" in ini_path.read_text(encoding="utf-8")

    updated = ue_inject_version.inject_version(uproj, "v0.3.0")
    assert updated["action"] == "updated"
    text_upd = ini_path.read_text(encoding="utf-8")
    assert "ProjectVersion=v0.3.0" in text_upd
    assert "ProjectVersion=v0.2.0" not in text_upd
    assert "ProjectName=Sandbox" in text_upd

    with pytest.raises(ValueError, match="비어"):
        ue_inject_version.inject_version(uproj, "   ")
    with pytest.raises(ValueError, match="개행"):
        ue_inject_version.inject_version(uproj, "v1.0.0\nEvilKey=1")


def test_ue_init_repo_lifecycle(tmp_path: Path) -> None:
    def fake_gh(args: list[str]) -> str:
        if args[0] == "variable":
            return json.dumps([{"name": "UE_REGISTRY"}])
        return json.dumps([{"name": "UE_REGISTRY_USER"}, {"name": "UE_REGISTRY_TOKEN"}])

    dry = ue_init_repo.init_repo(
        tmp_path,
        "ProjectTest/ProjectTest.uproject",
        gh_repo="E4-Unreal/project-test",
        dry_run=True,
        gh_runner=fake_gh,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["missing_variables"] == ["ARTIFACTS_ENDPOINT"]
    assert dry["missing_secrets"] == ["ARTIFACTS_ACCESS_KEY", "ARTIFACTS_SECRET_KEY"]
    assert not (tmp_path / ".github" / "config" / "ue.toml").exists()

    created = ue_init_repo.init_repo(
        tmp_path,
        "ProjectTest/ProjectTest.uproject",
        run_tests=False,
        lfs=False,
    )
    assert created["ok"] is True
    cfg = ue_config.load_config(tmp_path, check_uproject=False)
    assert cfg["project_name"] == "ProjectTest"
    assert cfg["test_filter"] == "ProjectTest."
    assert cfg["lfs"] is False
    assert cfg["ci_run_tests"] is False
    assert cfg["release_run_tests"] is False

    rel_yml = (tmp_path / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    assert "'!v*.dev*'" in rel_yml
    assert "pull-requests: read" in rel_yml
    prune_yml = (tmp_path / ".github" / "workflows" / "prune.yml").read_text(
        encoding="utf-8"
    )
    assert "default: ''" in prune_yml

    with pytest.raises(FileExistsError, match="충돌"):
        ue_init_repo.init_repo(tmp_path, "ProjectTest/ProjectTest.uproject")

    forced = ue_init_repo.init_repo(
        tmp_path,
        "ProjectTest/ProjectTest.uproject",
        force=True,
    )
    assert forced["ok"] is True
    assert ue_config.load_config(tmp_path, check_uproject=False)["lfs"] is True


SCREENS = {
    "map": "/Game/Maps/L_Main",
    "exec": "scalability 3,Game.Capture {out} ko",
    "baseline": "docs/ui/screens",
    "titles": "docs/ui/screens/titles.json",
}
SCREENS_RAW = {"uproject": "A.uproject", "ci": {"targets": ["Win64"]}, "screens": SCREENS}


def test_ue_config_screens_section() -> None:
    assert ue_config.parse_config(SCREENS_RAW)["screens"] == {
        **SCREENS,
        "max_ratio": ue_config.SCREENS_MAX_RATIO,
        "max_tile_ratio": ue_config.SCREENS_MAX_TILE_RATIO,
        "max_strong_tile_ratio": ue_config.SCREENS_MAX_STRONG_TILE_RATIO,
    }
    limits = {"max_ratio": 0, "max_tile_ratio": 0.1}
    config = ue_config.parse_config({**SCREENS_RAW, "screens": {**SCREENS, **limits}})
    assert (config["screens"]["max_ratio"], config["screens"]["max_tile_ratio"]) == (0.0, 0.1)


def test_ue_config_without_screens_keeps_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / ".github/config/ue.toml"
    config.parent.mkdir(parents=True)
    config.write_text('uproject = "Game/MyGame.uproject"\n', encoding="utf-8")
    assert ue_config.main(["--repo", str(tmp_path), "--no-check-uproject"]) == 0
    # 절 추가 전 출력을 그대로 옮긴 값
    assert capsys.readouterr().out == (
        '{"uproject":"Game/MyGame.uproject","project_name":"MyGame","test_filter":"MyGame.",'
        '"lfs":true,"ci_targets":["Linux"],"ci_run_tests":true,"skip_markers":[],'
        '"release_targets":["Win64","Linux"],"release_run_tests":true,'
        '"configuration":"Shipping","keep_dev":5,"artifacts_bucket":"unreal",'
        '"linux_variant":"dev-slim","windows_variant":"dev-minimal","cache_enabled":true,'
        '"cache_ddc":true,"cache_ubt_linux":true,"cache_ubt_win64":true,"cache_ubt":true,'
        '"windows_cache_root":"D:\\\\ue-cache","runner_light":"arc-linux-low",'
        '"runner_linux":"arc-linux-xlarge","runner_windows":"vm-windows-xlarge"}\n'
    )


@pytest.mark.parametrize(
    ("change", "match"),
    [
        *(
            ({"baseline": path}, "screens.baseline")
            for path in (
                "../out",
                "docs/../../out",
                "/etc",
                "C:/x",
                "C:x",
                "docs\\ui",
                "docs//ui",
                "./docs",
                "docs/ui/",
                ".git/x",
                "docs/a b",
                "",
            )
        ),
        ({"titles": "../titles.json"}, "screens.titles"),
        ({"titles": "docs/titles.txt"}, "screens.titles"),
        ({"map": "/Game/Main -log"}, "screens.map"),
        ({"map": "Main"}, "screens.map"),
        ({"exec": 'Capture {out}" -log'}, "screens.exec"),
        ({"exec": "Capture {out}; whoami"}, "screens.exec"),
        ({"exec": "Capture $env:X {out}"}, "screens.exec"),
        ({"exec": "Capture"}, "screens.exec"),
        ({"exec": "Capture {out} {out}"}, "screens.exec"),
        ({"max_ratio": 1}, "screens.max_ratio"),
        ({"max_tile_ratio": True}, "screens.max_tile_ratio"),
        ({"max_strong_tile_ratio": 2}, "screens.max_strong_tile_ratio"),
        ({"extra": 1}, "허용되지 않은 키"),
    ],
)
def test_ue_config_rejects_invalid_screens(change: dict[str, Any], match: str) -> None:
    with pytest.raises(ue_config.ConfigError, match=match):
        ue_config.parse_config({**SCREENS_RAW, "screens": {**SCREENS, **change}})


def test_ue_config_screens_needs_all_keys_and_win64() -> None:
    with pytest.raises(ue_config.ConfigError, match="필수 항목 누락 exec, titles"):
        partial = {"map": SCREENS["map"], "baseline": SCREENS["baseline"]}
        ue_config.parse_config({**SCREENS_RAW, "screens": partial})
    with pytest.raises(ue_config.ConfigError, match="Win64"):
        ue_config.parse_config({"uproject": "A.uproject", "screens": SCREENS})


Pixel = tuple[int, int, int]
GRAY: Pixel = (90, 90, 90)


def _write_png(
    path: Path, boxes: dict[tuple[int, int, int, int], Pixel] | None = None, size=(320, 180)
) -> None:
    """회색 바탕에 (x, y, 폭, 높이) 사각형을 그린 PNG. Pillow 없이 도는 환경용."""
    width, height = size
    rows = [bytearray(bytes(GRAY) * width) for _ in range(height)]
    for (x, y, w, h), color in (boxes or {}).items():
        for row in rows[y : y + h]:
            row[x * 3 : (x + w) * 3] = bytes(color) * w

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"".join(b"\0" + bytes(row) for row in rows))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


def _screens_repo(root: Path) -> Path:
    repo = root / "repo"
    config = repo / ".github/config/ue.toml"
    config.parent.mkdir(parents=True)
    lines = ['uproject = "Game.uproject"', "[ci]", 'targets = ["Win64"]', "[screens]"]
    lines += [f"{key} = {json.dumps(value)}" for key, value in SCREENS.items()]
    config.write_text("\n".join(lines), encoding="utf-8")
    (repo / "Game.uproject").write_text('{"EngineAssociation": "5.9"}', encoding="utf-8")
    titles = repo / SCREENS["titles"]
    titles.parent.mkdir(parents=True)
    titles.write_text('{"01_main": "첫 화면"}', encoding="utf-8")
    return repo


def _screens(command: str, repo: Path, *args: str | Path) -> subprocess.CompletedProcess[str]:
    """Pillow 가 필요한 명령은 PEP 723 의존과 함께 실제 스크립트로 실행."""
    script = ["uv", "run", "--script", str(SCRIPTS_DIR / "ue_screens.py"), command]
    return subprocess.run(
        [*script, *map(str, args), "--repo", str(repo)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def _check_screens(repo: Path, shots: Path, report: Path) -> tuple[int, dict[str, Any]]:
    done = _screens("check", repo, "--shots", shots, "--report", report)
    assert done.stdout, done.stderr
    return done.returncode, json.loads(done.stdout)


def _link_folder(link: Path, target: Path) -> None:
    """폴더 링크. Windows 는 권한이 필요 없는 정션."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_ue_screens_accept_then_check(tmp_path: Path) -> None:
    repo, shots, report = _screens_repo(tmp_path), tmp_path / "shots", tmp_path / "report"
    button = (40, 40, 60, 20)
    for name in ("01_main", "02_menu", "03_button", "04_gone"):
        _write_png(shots / f"{name}.png", {button: (30, 120, 200)})
    names = ["01_main", "02_menu", "03_button", "04_gone"]
    assert _screens("accept", repo, *names, "--shots", shots).returncode == 0
    code, result = _check_screens(repo, shots, report)
    assert (code, result["ok"], result["failed"]) == (0, True, [])
    assert result["attempts"] == 1
    assert [scene["ratio"] for scene in result["scenes"]] == [0, 0, 0, 0]
    assert [scene["worst_tile_ratio"] for scene in result["scenes"]] == [0, 0, 0, 0]

    # 패널 이동, 밝기가 비슷한 색 변화, 없어진 장면, 새 장면
    _write_png(shots / "02_menu.png", {(140, 40, 60, 20): (30, 120, 200)})
    _write_png(shots / "03_button.png", {button: (160, 85, 30)})
    (shots / "04_gone.png").unlink()
    _write_png(shots / "05_new.png")
    for name in ("ue.log", "ue-attempt1.log"):
        (shots / name).write_text("엔진 로그", encoding="utf-8")
    summary = tmp_path / "summary.md"
    done = _screens(
        "check", repo, "--shots", shots, "--report", report, "--summary", summary
    )
    result = json.loads(done.stdout)
    assert done.returncode == 1
    assert {scene["name"]: scene["status"] for scene in result["scenes"]} == {
        "01_main": "same",
        "02_menu": "changed",
        "03_button": "changed",
        "04_gone": "missing",
        "05_new": "new",
    }
    assert result["attempts"] == 2
    assert result["scenes"][0]["title"] == "첫 화면"
    assert result["scenes"][2]["worst_tile_ratio"] > 0.5
    assert json.loads((report / "result.json").read_text(encoding="utf-8")) == result
    assert {path.name for path in report.iterdir()} == {
        "result.json",
        "ue.log",
        "ue-attempt1.log",
        *(f"{name}.jpg" for name in result["failed"]),
    }
    text = summary.read_text(encoding="utf-8")
    assert all(f"`{name}`" in text for name in result["failed"]) and "01_main" not in text

    # 이름을 적은 장면만 교체하고 나머지는 그대로
    baseline = repo / SCREENS["baseline"]
    before = {path.name: path.read_bytes() for path in baseline.glob("*.jpg")}
    assert _screens("accept", repo, "02_menu", "--shots", shots).returncode == 0
    after = {path.name: path.read_bytes() for path in baseline.glob("*.jpg")}
    assert {name for name in after if after[name] != before.get(name)} == {"02_menu.jpg"}
    assert _screens("accept", repo, "05_new", "09_none", "--shots", shots).returncode == 1
    assert not (baseline / "05_new.jpg").exists()


def test_ue_screens_tile_limit_catches_small_change(tmp_path: Path) -> None:
    repo, shots, report = _screens_repo(tmp_path), tmp_path / "shots", tmp_path / "report"
    _write_png(shots / "a.png", size=(1920, 1080))
    assert _screens("accept", repo, "a", "--shots", shots).returncode == 0
    # 마지막 행은 높이 24화소만 남은 칸
    _write_png(shots / "a.png", {(1888, 1056, 32, 24): (250, 250, 250)}, size=(1920, 1080))
    code, result = _check_screens(repo, shots, report)
    scene = result["scenes"][0]
    assert code == 1
    assert scene["ratio"] < result["max_ratio"]
    assert scene["worst_tile_ratio"] == 1.0
    assert scene["worst_tile"] == [1888, 1056]


@pytest.mark.parametrize(
    ("size", "step", "code"),
    [
        ((6, 6), 120, 1),  # 글자 획 하나: 칸의 3.5% 지만 셈
        ((8, 8), 24, 0),  # 3D 배경의 흔들림: 넓어도 약함
        ((3, 3), 120, 0),  # 세도 아주 작음
    ],
)
def test_ue_screens_separates_glyph_from_jitter(
    tmp_path: Path, size: tuple[int, int], step: int, code: int
) -> None:
    repo, shots, report = _screens_repo(tmp_path), tmp_path / "shots", tmp_path / "report"
    base, box = (60, 60, 60), (72, 72, *size)
    _write_png(shots / "a.png", {(0, 0, 640, 480): base}, size=(640, 480))
    assert _screens("accept", repo, "a", "--shots", shots).returncode == 0
    changed = tuple(value + step for value in base)
    _write_png(shots / "a.png", {(0, 0, 640, 480): base, box: changed}, size=(640, 480))
    result = _check_screens(repo, shots, report)
    scene = result[1]["scenes"][0]
    assert result[0] == code, scene
    assert scene["ratio"] < result[1]["max_ratio"]
    assert scene["worst_tile_ratio"] < result[1]["max_tile_ratio"]


def test_ue_screens_check_fails_on_unusable_input(tmp_path: Path) -> None:
    repo, shots, report = _screens_repo(tmp_path), tmp_path / "shots", tmp_path / "report"
    code, result = _check_screens(repo, shots, report)
    assert (code, result["scenes"]) == (1, [])  # 기준도 촬영도 없음

    _write_png(shots / "a.png")
    _write_png(shots / "b.png")
    _write_png(shots / "c.png")
    assert _screens("accept", repo, "a", "b", "c", "--shots", shots).returncode == 0
    (shots / "a.png").write_bytes((shots / "a.png").read_bytes()[:60])  # 쓰다 만 파일
    _write_png(shots / "b.png", size=(320, 200))
    _write_png(shots / "c.png", size=(5000, 4000))
    code, result = _check_screens(repo, shots, report)
    assert code == 1
    assert [scene["status"] for scene in result["scenes"]] == ["error", "changed", "error"]


def test_ue_screens_rejects_links_and_bad_names(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _write_png(outside / "a.png")
    repo = _screens_repo(tmp_path)
    baseline = repo / SCREENS["baseline"]
    shutil.rmtree(baseline.parent)
    _link_folder(baseline.parent, outside)  # 중간 폴더가 저장소 밖을 가리킴
    with pytest.raises(ue_screens.ScreensError, match="링크"):
        ue_screens.repo_path(repo, SCREENS["baseline"])
    accept = ["accept", "a", "--repo", str(repo), "--shots", str(outside)]
    assert ue_screens.main(accept) == 1
    assert [path.name for path in outside.iterdir()] == ["a.png"]

    link = tmp_path / "link"
    _link_folder(link, outside)
    with pytest.raises(ue_screens.ScreensError, match="링크"):
        ue_screens.list_scenes(link, ".png")
    with pytest.raises(ue_screens.ScreensError, match="링크"):
        ue_screens.read_file(link, 10)
    with pytest.raises(ue_screens.ScreensError, match="초과"):
        ue_screens.read_file(outside / "a.png", 10)
    for name in ("a b.png", "a.PNG", "한글.png", "a.b.png", "a.jpg"):
        folder = tmp_path / f"names{len(name)}"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_bytes(b"")
        with pytest.raises(ue_screens.ScreensError, match="이름"):
            ue_screens.list_scenes(folder, ".png")
        path.unlink()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows 파일 심볼릭 링크는 관리자 권한 필요")
def test_ue_screens_rejects_file_symlink(tmp_path: Path) -> None:
    target = tmp_path / "secret"
    target.write_text("x", encoding="utf-8")
    (tmp_path / "a.png").symlink_to(target)
    with pytest.raises(ue_screens.ScreensError, match="링크"):
        ue_screens.read_file(tmp_path / "a.png", 10)


def test_ue_screens_engine_args(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CFG", json.dumps(ue_config.parse_config(SCREENS_RAW)))
    base = ["engine-args", "--config-env", "CFG", "--workspace", "C:\\workspace"]
    assert ue_screens.main([*base, "--out", "C:/shots"]) == 0
    assert json.loads(capsys.readouterr().out)["args"] == (
        "C:\\workspace\\A.uproject /Game/Maps/L_Main -game -warp -RenderOffscreen -unattended"
        " -nosplash -nosound -windowed -ResX=1920 -ResY=1080 -ForceRes"
        " -dpcvars=r.AntiAliasingMethod=2,r.Nanite=0 -UseFixedTimeStep -FPS=30"
        ' -forcelogflush -abslog=C:\\shots\\ue.log "-ExecCmds=scalability 3,Game.Capture C:/shots ko"'
    )
    for out in ("C:/my shots", 'C:/a"b', "C:/a,quit"):
        assert ue_screens.main([*base, "--out", out]) == 1
    monkeypatch.setenv("CFG", json.dumps(ue_config.parse_config({"uproject": "A.uproject"})))
    assert ue_screens.main([*base, "--out", "C:/shots"]) == 1


def test_ue_screens_capture_refuses_stale_shots(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _screens_repo(tmp_path)
    engine = tmp_path / "engine"
    executable = engine / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
    args = ["capture", "--repo", str(repo), "--out", str(tmp_path / "shots")]
    args += ["--engine", str(engine)]
    assert ue_screens.main([*args, "--dry-run"]) == 1  # 엔진 없음
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"")
    capsys.readouterr()
    assert ue_screens.main([*args, "--dry-run"]) == 0
    assert "-ExecCmds=" in json.loads(capsys.readouterr().out)["command"]
    _write_png(tmp_path / "shots/old.png")
    assert ue_screens.main(args) == 1
    assert "이전 PNG" in capsys.readouterr().err


REMOVED_LOG = "LogD3D12RHI: Error: GPU crash detected:\n- Device 0 Removed: DXGI_ERROR_DEVICE_REMOVED"
ENDED_LOG = "LogWindows: FPlatformMisc::RequestExit(0, <NoCallSiteInfo>)"
CUT_LOG = "LogMeshUtilities: Finished distance field build"


@pytest.mark.parametrize(
    ("runs", "code", "attempts"),
    [
        ([(REMOVED_LOG, 0, False), (ENDED_LOG, 2, False)], 0, 2),
        ([(REMOVED_LOG, 0, False)] * 4 + [(ENDED_LOG, 2, False)], 0, 5),
        ([(REMOVED_LOG, 0, False)] * 5, 1, 5),  # 다섯 번까지만
        ([(REMOVED_LOG, 0, False), ("느림", 0, True)], 1, 2),
        ([("[HudCapture] 촬영 실패: 준비 안 됨\n" + ENDED_LOG, 0, False)], 1, 1),
        ([("Fatal error: Assertion failed", 0, False)], 1, 1),
        ([(REMOVED_LOG, 2, False), (ENDED_LOG, 1, False)], 0, 2),  # 찍다 끊기면 처음부터
        ([("Fatal error", 1, False)], 0, 1),  # 다른 이유로 일부만 찍힘: check 가 판정
        ([(REMOVED_LOG, 0, True)], 1, 1),  # 시간 초과
        ([(CUT_LOG, 0, False), (ENDED_LOG, 2, False)], 0, 2),  # 이유를 못 남기고 끊김
        ([(CUT_LOG, 0, False)] * 5, 1, 5),
    ],
)
def test_ue_screens_capture_retries_only_interrupted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runs: list[tuple[str, int, bool]],
    code: int,
    attempts: int,
) -> None:
    repo, out = _screens_repo(tmp_path), tmp_path / "shots"
    executable = tmp_path / "engine/Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"")
    out.mkdir()
    (out / "ue-attempt1.log").write_text("지난 실행", encoding="utf-8")
    logs = [log for log, _, _ in runs]
    timeouts: list[float] = []

    def run(command: list[str], stdout: Path, timeout: float) -> bool:
        log, shots, timed_out = runs.pop(0)
        assert not (out / "ue.log").exists()
        timeouts.append(timeout)
        (out / "ue.log").write_text(log, encoding="utf-8")
        stdout.write_text(f"stdout {len(timeouts)}", encoding="utf-8")
        for index in range(shots):
            _write_png(out / f"s{index}.png")
        time.sleep(0.02)
        return timed_out

    monkeypatch.setattr(ue_screens, "run_process", run)
    last_shots = runs[-1][1]
    args = ["capture", "--repo", str(repo), "--out", str(out), "--timeout-minutes", "1"]
    assert ue_screens.main([*args, "--engine", str(tmp_path / "engine")]) == code
    captured = capsys.readouterr()
    assert json.loads(captured.out)["attempts"] == attempts == len(timeouts)
    assert not runs
    assert captured.err.count("::warning") == attempts - 1
    assert len(list(out.glob("*.png"))) == last_shots  # 끊긴 시도의 PNG 는 남지 않음
    failed = {path.name for path in out.glob("ue-attempt*.log")}
    assert failed == {f"ue-attempt{number}.log" for number in range(1, attempts)}
    assert (out / "ue.log").read_text(encoding="utf-8") == logs[-1]
    if attempts > 1:
        assert timeouts[-1] < timeouts[0] <= 60  # 모든 시도가 제한 하나를 나눠 씀
        assert (out / "ue-attempt1.log").read_text(encoding="utf-8") == logs[0]
        assert (out / "stdout-attempt1.log").read_text(encoding="utf-8") == "stdout 1"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 컨테이너용 PowerShell 스크립트")
@pytest.mark.parametrize(
    ("first_log", "first_shot", "second_shot", "code", "retried"),
    [
        ("DXGI_ERROR_DEVICE_REMOVED", False, True, 0, True),
        ("DXGI_ERROR_DEVICE_REMOVED", True, True, 0, True),
        ("DXGI_ERROR_DEVICE_REMOVED", False, False, 23, True),
        ("Finished distance field build", False, True, 0, True),
        ("RequestExit", False, True, 23, False),
        ("Fatal error", False, True, 23, False),
        ("Fatal error", True, True, 0, False),
    ],
)
def test_ue_screens_container_retry(
    tmp_path: Path, first_log: str, first_shot: bool, second_shot: bool, code: int, retried: bool
) -> None:
    """엔진 자리에 cmd.exe 를 두고 컨테이너 스크립트를 실제로 실행."""
    engine, out = tmp_path / "Engine", tmp_path / "out"
    binaries = engine / "Binaries/Win64"
    binaries.mkdir(parents=True)
    out.mkdir()
    shutil.copy(os.environ["COMSPEC"], binaries / "UnrealEditor-Cmd.exe")
    lines = [
        "@echo off",
        f"if exist {tmp_path}\\ran goto second",
        f"echo x> {tmp_path}\\ran",
        f"echo {first_log}> {out}\\ue.log",
        *([f"echo x> {out}\\partial.png"] if first_shot else []),
        "exit 3",
        ":second",
        f"echo {first_log}> {out}\\ue.log",
        *([f"echo x> {out}\\a.png"] if second_shot else []),
        "exit 0",
    ]
    fake = tmp_path / "fake.cmd"
    fake.write_text("\n".join(lines), encoding="utf-8")
    source = (SCRIPTS_DIR / "ue_screens_container.ps1").read_text(encoding="utf-8-sig")
    script = tmp_path / "capture.ps1"
    source = source.replace("C:\\UnrealEngine\\Engine", str(engine))
    # 이 PC 의 에디터가 띄운 캐시 서버를 기다리지 않게 함
    source = source.replace("Get-Process zenserver", "Get-Process zenserver-test")
    script.write_text(source, encoding="utf-8-sig")
    values = {"ARGS": f"/c {fake}", "OUT": str(out), "MINUTES": "1", "TARGET": ""}
    done = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **{f"UE_SCREENS_{key}": value for key, value in values.items()}},
        timeout=150,
    )
    assert done.returncode == code, done.stdout + done.stderr
    assert ("RETRY" in done.stdout) == retried
    assert (out / "ue-attempt1.log").exists() == retried
    assert (out / "stdout-attempt1.log").exists() == retried
    assert (out / "partial.png").exists() == (first_shot and not retried)


def test_ue_screens_timeout_kills_only_own_tree(tmp_path: Path) -> None:
    """시간 제한에 걸리면 자손까지 끝나고 남의 프로세스는 유지."""
    child_pid = tmp_path / "child.pid"
    idle = "import time; time.sleep(60)"
    parent = (
        "import pathlib, subprocess, sys, time;"
        f"p = subprocess.Popen([sys.executable, '-c', {idle!r}]);"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(p.pid));"
        "time.sleep(60)"
    )
    code = f"""
import pathlib, subprocess, sys
sys.path.insert(0, {str(SCRIPTS_DIR)!r})
import psutil, ue_screens
other = subprocess.Popen([sys.executable, "-c", {idle!r}])
try:
    log = pathlib.Path({str(tmp_path / "out.log")!r})
    timed_out = ue_screens.run_process([sys.executable, "-c", {parent!r}], log, 5)
    child = int(pathlib.Path({str(child_pid)!r}).read_text())
    alive = psutil.pid_exists(child) and psutil.Process(child).status() != "zombie"
    print(timed_out, alive, other.poll() is None)
finally:
    other.kill()
"""
    done = subprocess.run(
        ["uv", "run", "--no-project", "--with", "psutil", "python", "-c", code],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
    )
    assert done.stdout.split() == ["True", "False", "True"], done.stderr


def _cache(command: str, root: Path, work: Path, capsys: pytest.CaptureFixture[str]) -> Any:
    args = [command, "--root", str(root), "--repo-name", "game", "--work", str(work)]
    assert ue_screens_cache.main(args) == 0
    return json.loads(capsys.readouterr().out)


def test_ue_screens_cache_round_trip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root, work = tmp_path / "cache", tmp_path / "work"
    current = root / "screens-ddc/game"
    assert _cache("restore", root, work, capsys)["hit"] is False
    assert work.is_dir() and not root.exists()
    (work / "Zen").mkdir()
    (work / "Zen/a.bin").write_bytes(b"one")
    assert _cache("save", root, work, capsys)["bytes"] == 3
    (work / "Zen/a.bin").write_bytes(b"four")
    _cache("save", root, work, capsys)
    assert [path.name for path in current.parent.iterdir()] == ["game"]

    # PR 이 사본을 고쳐도 원본 유지
    copy = tmp_path / "pr"
    assert _cache("restore", root, copy, capsys)["hit"] is True
    (copy / "Zen/a.bin").write_bytes(b"bad")
    assert (current / "Zen/a.bin").read_bytes() == b"four"

    # 교체 도중 멈춰 .prev 만 남은 경우: 읽기는 옮기지 않고 사용, 저장은 복구
    current.rename(current.with_name("game.prev"))
    assert _cache("restore", root, copy, capsys)["hit"] is True
    assert not current.exists()
    _cache("save", root, copy, capsys)
    assert [path.name for path in current.parent.iterdir()] == ["game"]


def test_ue_screens_cache_locked_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, work = tmp_path / "cache", tmp_path / "work"
    current = root / "screens-ddc/game"
    current.mkdir(parents=True)
    (current / "a").write_bytes(b"old")
    failures = ["locked"] * 2

    def copy(source: Path, target: Path) -> None:
        shutil.copytree(source, target)
        if failures:
            raise PermissionError(failures.pop())

    waits: list[float] = []
    monkeypatch.setattr(ue_screens_cache, "sleep", waits.append)
    monkeypatch.setattr(
        ue_screens_cache, "shutil", Namespace(copytree=copy, rmtree=shutil.rmtree)
    )
    assert _cache("restore", root, work, capsys)["hit"] is True
    assert len(waits) == 2

    failures += ["locked"] * 3
    assert _cache("restore", root, work, capsys)["hit"] is False
    assert list(work.iterdir()) == []  # 반쯤 복사된 캐시를 남기지 않음

    (work / "b").write_bytes(b"new")
    failures += ["locked"] * 3
    args = ["save", "--root", str(root), "--repo-name", "game", "--work", str(work)]
    assert ue_screens_cache.main(args) == 1
    assert (current / "a").read_bytes() == b"old"


def test_ue_screens_cache_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, work = tmp_path / "cache", tmp_path / "work"
    current = root / "screens-ddc/game"
    current.mkdir(parents=True)
    (current / "a").write_bytes(b"12345")
    assert ue_screens_cache.restore(root, "game", work, fresh_over=4)["hit"] is False
    assert ue_screens_cache.restore(root, "game", work, fresh_over=5)["hit"] is True
    empty = tmp_path / "empty"
    empty.mkdir()
    args = ["save", "--root", str(root), "--work", str(empty), "--repo-name"]
    assert ue_screens_cache.main([*args, "game"]) == 1
    assert (current / "a").exists()
    with pytest.raises(SystemExit) as error:
        ue_screens_cache.main([*args, "../x"])
    assert error.value.code == 2


CACHE_SCREENS = {"map": "/Game/M", "exec": "Capture {out}"}


def _cache_app(repo: Path) -> Path:
    _tagged_repo(
        repo,
        {
            "Game/Game.uproject": "1",
            "Game/Config/DefaultEngine.ini": "1",
            "Game/Content/M.uasset": "1",
            "Game/Shaders/a.usf": "1",
            "Game/Source/A.cpp": CODE_TEXT,
        },
    )
    return repo


def _fresh(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    image: str = "sha256:one",
    screens: dict[str, str] = CACHE_SCREENS,
) -> dict[str, Any]:
    output = tmp_path / "out.txt"
    output.unlink(missing_ok=True)
    monkeypatch.setenv("UE_TEST_CACHE_CONFIG", json.dumps({"screens": screens}))
    args = ["fresh", "--root", str(tmp_path / "cache"), "--repo-name", "game"]
    args += ["--repo", str(tmp_path / "app"), "--config-env", "UE_TEST_CACHE_CONFIG"]
    args += [f"--image-id={image}", "--github-output", str(output)]
    assert ue_screens_cache.main(args) == 0
    result = dict(json.loads(capsys.readouterr().out))
    lines = output.read_text(encoding="utf-8").splitlines()
    assert f"fresh={str(result['fresh']).lower()}" in lines
    assert f"key={result['key']}" in lines
    return result


def _save_key(tmp_path: Path, capsys: pytest.CaptureFixture[str], key: str) -> int:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    (work / "a.bin").write_bytes(b"ddc")
    args = ["save", "--root", str(tmp_path / "cache"), "--repo-name", "game"]
    # 워크플로와 같은 단일 토큰 형식. 빈 키도 인자로 전달
    code = ue_screens_cache.main([*args, "--work", str(work), f"--key={key}"])
    capsys.readouterr()
    return code


@pytest.fixture
def cached_app(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Path:
    """캐시와 키를 한 번 저장한 저장소."""
    repo = _cache_app(tmp_path / "app")
    first = _fresh(tmp_path, capsys, monkeypatch)
    assert first["fresh"] is False and first["key"]
    assert _save_key(tmp_path, capsys, first["key"]) == 0
    return repo


def test_ue_screens_cache_fresh_same_key(
    tmp_path: Path,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _fresh(tmp_path, capsys, monkeypatch)["fresh"] is True


@pytest.mark.parametrize(
    ("rel", "fresh"),
    [
        pytest.param("Game/Shaders/a.usf", False, id="shader"),
        pytest.param("Game/Shaders/b.USH", False, id="shader-header"),
        pytest.param("Game/Content/M.uasset", False, id="asset"),
        pytest.param("Game/Content/N.umap", False, id="map"),
        pytest.param("Game/Game.uproject", False, id="project"),
        pytest.param("Game/Plugins/P/P.uplugin", False, id="plugin"),
        pytest.param("Game/Config/DefaultEngine.ini", False, id="nested-config"),
        pytest.param("Game/Source/A.cpp", True, id="cpp-only"),
        pytest.param("docs/a.md", True, id="docs-only"),
    ],
)
def test_ue_screens_cache_fresh_by_changed_file(
    tmp_path: Path,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    rel: str,
    fresh: bool,
) -> None:
    _commit(cached_app, {rel: "changed"})
    assert _fresh(tmp_path, capsys, monkeypatch)["fresh"] is fresh


@pytest.mark.parametrize(
    "change",
    [{"image": "sha256:two"}, {"screens": {**CACHE_SCREENS, "map": "/Game/Other"}}],
    ids=["image", "screens"],
)
def test_ue_screens_cache_fresh_by_setting(
    tmp_path: Path,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
) -> None:
    assert _fresh(tmp_path, capsys, monkeypatch, **change)["fresh"] is False


def test_ue_screens_cache_fresh_by_submodule(
    tmp_path: Path,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = tmp_path / "child"
    _tagged_repo(child, {"a.txt": "1"})
    _git(cached_app, "-c", "protocol.file.allow=always", "submodule", "add", str(child), "Plugins/S")
    _commit(cached_app, {})
    added = _fresh(tmp_path, capsys, monkeypatch)
    assert added["fresh"] is False
    assert _save_key(tmp_path, capsys, added["key"]) == 0

    checkout = cached_app / "Plugins/S"
    _commit(checkout, {"a.txt": "2"})
    _commit(cached_app, {})
    assert _fresh(tmp_path, capsys, monkeypatch)["fresh"] is False


@pytest.mark.parametrize(
    ("age_days", "fresh"),
    [(6.9, True), (7.1, False), (-1.0, False)],
    ids=["within", "expired", "future"],
)
def test_ue_screens_cache_fresh_by_age(
    tmp_path: Path,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    age_days: float,
    fresh: bool,
) -> None:
    later = time.time() + age_days * 86400
    monkeypatch.setattr(ue_screens_cache, "now", lambda: later)
    assert _fresh(tmp_path, capsys, monkeypatch)["fresh"] is fresh


@pytest.mark.parametrize("damage", ["no-key", "corrupt-key", "no-cache"])
def test_ue_screens_cache_fresh_needs_key_and_cache(
    tmp_path: Path,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    key_file = tmp_path / "cache/screens-ddc/game.key.json"
    if damage == "no-key":
        key_file.unlink()
    elif damage == "corrupt-key":
        key_file.write_text("[", encoding="utf-8")
    else:
        shutil.rmtree(tmp_path / "cache/screens-ddc/game")
    assert _fresh(tmp_path, capsys, monkeypatch)["fresh"] is False


def test_ue_screens_cache_fresh_failure_refreshes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "app").mkdir()  # git 저장소 아님
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    result = _fresh(tmp_path, capsys, monkeypatch)
    assert result["fresh"] is False and result["key"] == ""


def test_ue_screens_cache_empty_image_id_refreshes(
    tmp_path: Path,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _fresh(tmp_path, capsys, monkeypatch, image="")
    assert result["fresh"] is False and result["key"] == ""


def test_ue_screens_cache_failed_save_keeps_old_key(
    tmp_path: Path,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_file = tmp_path / "cache/screens-ddc/game.key.json"
    before = key_file.read_bytes()

    def broken(source: Path, target: Path) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(ue_screens_cache, "sleep", lambda seconds: None)
    monkeypatch.setattr(ue_screens_cache, "shutil", Namespace(copytree=broken, rmtree=shutil.rmtree))
    assert _save_key(tmp_path, capsys, "new-key") == 1
    assert key_file.read_bytes() == before


def test_ue_screens_cache_save_without_key_drops_old_key(
    tmp_path: Path, cached_app: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save_key(tmp_path, capsys, "") == 0
    assert not (tmp_path / "cache/screens-ddc/game.key.json").exists()


def test_ue_screens_cache_workflow_order() -> None:
    """키 판정 뒤에만 빌드·저장, 저장은 판정 키 사용."""
    text = (SCRIPTS_DIR.parent / ".github/workflows/ue-screens-cache.yml").read_text(
        encoding="utf-8"
    )
    assert text.index("ue_screens_cache.py fresh") < text.index("ue_screens_run.ps1")
    assert text.count("if: ${{ steps.key.outputs.fresh != 'true' }}") == 2
    # PowerShell 은 빈 변수를 인자에서 빼므로 `이름=값` 한 토큰 필요
    assert '"--key=$env:CACHE_KEY"' in text
    assert '"--image-id=$imageId"' in text
    assert "continue-on-error" not in text
    release = (SCRIPTS_DIR.parent / ".github/workflows/ue-release.yml").read_text(encoding="utf-8")
    assert "gh workflow run screens-cache.yml" in release
    assert "\n  screens-cache:\n" not in release


def _head(repo: Path) -> str:
    command = ["git", "-C", str(repo), "rev-parse", "HEAD"]
    done = subprocess.run(command, capture_output=True, encoding="utf-8", check=True, timeout=30)
    return done.stdout.strip()


def _screen_notes(repo: Path, bodies: dict[int, str | None] | None = None) -> str:
    head = _head(repo)

    def gh(args: list[str]) -> str:
        path = args[1]
        if "/pulls/" in path:
            return json.dumps({"body": (bodies or {})[int(path.rpartition("/")[2])]})
        commits = [
            {"sha": f"{number:040x}", "commit": {"message": f"feat: 화면 (#{number})"}}
            for number in bodies or {}
        ]
        return json.dumps({"total_commits": len(commits), "commits": commits})

    source = ue_release_notes.ScreenSource(repo, SCREENS)
    return ue_release_notes.build_notes(
        NOTES_REPO, "v0.2.0", "v0.1.0", head, "5.9", [WIN_ASSET], gh, screen_source=source
    )


def _tagged_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, files, "v0.1.0")
    return _head(repo)


def test_ue_release_notes_changed_screens(tmp_path: Path) -> None:
    repo, folder = tmp_path / "app", SCREENS["baseline"]
    titles = json.dumps({"01_main": "첫 | <화면>", "03_new": "새 창"}, ensure_ascii=False)
    before = _tagged_repo(
        repo,
        {
            f"{folder}/01_main.jpg": "a",
            f"{folder}/02_same.jpg": "a",
            f"{folder}/04_gone.jpg": "z",
            SCREENS["titles"]: titles,
        },
    )
    (repo / folder / "04_gone.jpg").unlink()
    _commit(
        repo,
        {
            f"{folder}/01_main.jpg": "b",
            f"{folder}/03_new.jpg": "c",
            f"{folder}/README.md": "d",
            f"{folder}/sub/05_deep.jpg": "e",
        },
    )
    extra = f"## 화면 비교\n**챔버**\n\n![이후]({IMAGE.format(ref='x', name='chamber')})"
    notes = _screen_notes(repo, {1: extra})
    section = notes.partition("## 화면 비교\n\n")[2].partition("\n\n## ")[0]
    head = _head(repo)
    url = f"https://github.com/{NOTES_REPO}/blob/{{}}/{folder}/{{}}.jpg?raw=true"
    chamber = IMAGE.format(ref=f"{1:040x}", name="chamber")
    assert section == (
        "**첫 | &lt;화면>**\n\n| 이전 | 이후 |\n|---|---|\n"
        f"| ![이전]({url.format(before, '01_main')}) | ![이후]({url.format(head, '01_main')}) |\n\n"
        f"**새 창 (새 화면)**\n\n| 이후 |\n|---|\n| ![이후]({url.format(head, '03_new')}) |\n\n"
        "없어진 화면: 04_gone\n\n"
        f"**챔버 (#1)**\n\n![이후]({chamber})"
    )


def test_ue_release_notes_screen_limit_and_first_baseline(tmp_path: Path) -> None:
    repo, folder = tmp_path / "app", SCREENS["baseline"]
    _tagged_repo(repo, {"README.md": "x"})
    first = {f"{folder}/s{index:02}.jpg": "a" for index in range(12)}
    _commit(repo, first)
    notes = _screen_notes(repo)
    assert "기준 화면 12장 추가" in notes and "![" not in notes

    _git(repo, "tag", "-f", "v0.1.0")
    _commit(repo, dict.fromkeys(first, "b"))
    section = "## 화면 비교\n**챔버**\n\n![이후](https://example.com/a.png)"
    notes = _screen_notes(repo, {1: section})
    assert notes.count("![이후]") == notes.count("![이전]") == ue_release_notes.MAX_COMPARISONS
    assert "그 밖에 바뀐 화면: s10, s11" in notes
    assert "챔버" not in notes


def test_ue_release_notes_screen_failure_keeps_rest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    section = "## 화면 비교\n**챔버**\n\n![이후](https://example.com/a.png)"
    repo = tmp_path / "missing"
    source = ue_release_notes.ScreenSource(repo, SCREENS)
    gh = _FakeGitHub(["feat: 화면 (#1)"], {1: section})
    notes = ue_release_notes.build_notes(
        NOTES_REPO, TAG, PREVIOUS, "HEADSHA", "5.9", [WIN_ASSET], gh, screen_source=source
    )
    assert "**챔버 (#1)**" in notes and "## 다운로드" in notes
    assert "기준 화면 비교 실패" in capsys.readouterr().err


CHANGES_RAW = {
    "uproject": "A.uproject",
    "changes": {"docs": ["docs/**", "**/*.md"]},
    "python": {"tests": ["pytest -q tests"]},
}


def test_ue_config_changes_and_python_sections() -> None:
    config = ue_config.parse_config(CHANGES_RAW)
    assert config["changes_docs"] == ["docs/**", "**/*.md"]
    assert config["python_tests"] == ["pytest -q tests"]
    plain = ue_config.parse_config({"uproject": "A.uproject"})
    assert "changes_docs" not in plain and "python_tests" not in plain


@pytest.mark.parametrize(("section", "key"), [("changes", "docs"), ("python", "tests")])
@pytest.mark.parametrize("value", [[], [""], ["  "], [1], "docs/**", None])
def test_ue_config_rejects_invalid_changes_python(section: str, key: str, value: Any) -> None:
    table = {} if value is None else {key: value}
    with pytest.raises(ue_config.ConfigError, match=rf"{section}"):
        ue_config.parse_config({"uproject": "A.uproject", section: table})


@pytest.mark.parametrize("section", ["changes", "python"])
def test_ue_config_rejects_unknown_key_in_new_sections(section: str) -> None:
    raw = {**CHANGES_RAW, section: {**CHANGES_RAW[section], "extra": ["x"]}}
    with pytest.raises(ue_config.ConfigError, match="extra"):
        ue_config.parse_config(raw)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("**/*.md", "README.md", True),
        ("**/*.md", "a/b.md", True),
        ("**/*.md", "a/b.mdx", False),
        ("docs/**", "docs/a/b.png", True),
        ("docs/**", "docsx/a", False),
        ("docs/**", "docs", False),
        ("docs/**", "a/docs/b", False),
        ("docs/**", "Docs/a", False),
        ("*.md", "a/b.md", False),
        ("a/**/b", "a/b", True),
        ("a/**/b", "a/x/y/b", True),
        ("a/**/b", "a/xb", False),
        ("a/*", "a/b/c", False),
        ("a.b", "axb", False),
        ("docs/[x].md", "docs/x.md", False),
        ("**", "a/b/c", True),
    ],
)
def test_ue_changes_glob(pattern: str, path: str, expected: bool) -> None:
    assert bool(ue_changes.glob_regex(pattern).fullmatch(path)) is expected


DOCS_CONFIG = {
    "changes_docs": ["docs/**", "**/*.md", ".github/**"],
    "screens": {"baseline": "docs/ui/screens", "titles": "docs/meta/titles.json"},
}


def _classify(
    tmp_path: Path,
    change: dict[str, str],
    config: dict[str, Any] = DOCS_CONFIG,
    *extra: str,
    rename: tuple[str, str] | None = None,
    pr: str = "7",
) -> str:
    repo = tmp_path / "app"
    base = _tagged_repo(repo, {"Source/A.cpp": CODE_TEXT, "README.md": "x"})
    if rename:
        (repo / rename[1]).parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", *rename)
    if change or rename:
        _commit(repo, change)
    output = tmp_path / "out.txt"
    env_name = "UE_TEST_CHANGES_CONFIG"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(env_name, json.dumps(config))
        args = ["--repo", str(repo), "--config-env", env_name, "--base", base]
        args += ["--github-output", str(output), "--pr-number", pr, *extra]
        assert ue_changes.main(args) == 0
    return output.read_text(encoding="utf-8").strip()


def test_ue_changes_docs_only(tmp_path: Path) -> None:
    change = {"README.md": "y", "docs/a/b.png": "p", "docs/한글 문서.txt": "k"}
    assert _classify(tmp_path, change) == "docs_only=true\nunreal_skip=true"


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"README.md": "y", "Source/B.cpp": "b"},
        {"docs/ui/screens/01_main.png": "p"},
        {"docs/UI/Screens/01_main.png": "p"},
        {"docs/meta/titles.json": "{}"},
        {".github/config/ue.toml": "x"},
    ],
    ids=["empty", "code", "baseline", "baseline-case", "titles", "config"],
)
def test_ue_changes_needs_full(tmp_path: Path, change: dict[str, str]) -> None:
    assert _classify(tmp_path, change) == "docs_only=false\nunreal_skip=false"


def test_ue_changes_code_moved_into_docs(tmp_path: Path) -> None:
    rename = ("Source/A.cpp", "docs/A.cpp")
    assert _classify(tmp_path, {}, rename=rename) == "docs_only=false\nunreal_skip=false"


@pytest.mark.parametrize(
    ("config", "extra", "pr"),
    [
        (DOCS_CONFIG, (), ""),
        (DOCS_CONFIG, ("--force-full",), "7"),
        ({"screens": DOCS_CONFIG["screens"]}, (), "7"),
    ],
    ids=["no-pr", "forced", "no-docs-list"],
)
def test_ue_changes_full_by_condition(
    tmp_path: Path, config: dict[str, Any], extra: tuple[str, ...], pr: str
) -> None:
    assert _classify(tmp_path, {"README.md": "y"}, config, *extra, pr=pr) == "docs_only=false\nunreal_skip=false"


def test_ue_changes_without_screens_section(tmp_path: Path) -> None:
    config = {"changes_docs": ["docs/**"]}
    change = {"docs/ui/screens/01_main.png": "p"}
    assert _classify(tmp_path, change, config) == "docs_only=true\nunreal_skip=true"


def test_ue_changes_git_failure_is_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tagged_repo(tmp_path / "app", {"README.md": "x"})
    monkeypatch.setenv("UE_TEST_CHANGES_CONFIG", json.dumps(DOCS_CONFIG))
    output = tmp_path / "out.txt"
    args = ["--repo", str(tmp_path / "app"), "--config-env", "UE_TEST_CHANGES_CONFIG"]
    args += ["--base", "0" * 40, "--github-output", str(output), "--pr-number", "7"]
    assert ue_changes.main(args) == 1
    assert not output.exists()


def _python_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: list[str]
) -> tuple[int, str]:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("UE_TEST_PY_CONFIG", json.dumps({"python_tests": commands}))
    args = ["--config-env", "UE_TEST_PY_CONFIG", "--cwd", str(tmp_path)]
    code = ue_python_tests.main([*args, "--summary", str(summary)])
    return code, summary.read_text(encoding="utf-8")


def _python_command(code: str) -> str:
    return f'"{Path(sys.executable).as_posix()}" -c "{code}"'


def test_ue_python_tests_runs_all_in_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write = _python_command("open('ran', 'w').close(); print('출력 확인')")
    code, summary = _python_tests(tmp_path, monkeypatch, [write])
    out = capsys.readouterr().out
    assert code == 0 and (tmp_path / "ran").is_file()
    assert "::group::" in out and "::endgroup::" in out and "출력 확인" in out
    assert "| 0 |" in summary


def test_ue_python_tests_continues_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = [
        _python_command("raise SystemExit(3)"),
        "no-such-program-ue-test --x",
        'broken "quote',
        _python_command("open('ran', 'w').close()"),
    ]
    code, summary = _python_tests(tmp_path, monkeypatch, commands)
    assert code == 1 and (tmp_path / "ran").is_file()
    rows = [line for line in summary.splitlines() if line.startswith("| `")]
    assert [row.split(" | ")[1] for row in rows] == ["3", "127", "127", "0"]


def test_ue_python_tests_without_commands_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UE_TEST_PY_CONFIG", "{}")
    assert ue_python_tests.main(["--config-env", "UE_TEST_PY_CONFIG"]) == 1


def _job(name: str) -> str:
    """ue-ci.yml 의 job 하나. CI 검증 환경에 PyYAML 이 없어 텍스트로 분리."""
    text = (SCRIPTS_DIR.parent / ".github/workflows/ue-ci.yml").read_text(encoding="utf-8")
    body = text.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [a-z0-9-]+:\n", body)[0]


def test_ue_ci_merge_waits_for_python_tests() -> None:
    merge = _job("merge")
    assert re.search(r"needs: \[[^\]]*\btest-python\b", merge)
    condition = merge.split("    if: >-", 1)[1].split("    runs-on:", 1)[0]
    token = merge.split("id: app-token", 1)[1].split("uses:", 1)[0]
    gate = merge.split("id: gate", 1)[1].split("- name:", 1)[0]
    for result in ("failure", "cancelled"):
        for job in ("test-linux", "test-win64", "test-python"):
            assert f"needs.{job}.result == '{result}'" in condition
        for name in ("LIN_RES", "WIN_RES", "PY_RES"):
            assert f'"${name}" = "{result}"' in gate
    for status in ("success", "skipped"):
        assert f"needs.test-python.result == '{status}'" in token
    assert "PY_RES: ${{ needs.test-python.result }}" in gate


def test_ue_ci_python_job_has_no_secrets() -> None:
    job = _job("test-python")
    assert "secrets." not in job and "token:" not in job
    assert job.count("persist-credentials: false") == 2
    permissions = job.split("    permissions:\n", 1)[1].split("    steps:", 1)[0]
    lines = permissions.strip().splitlines()
    assert len(lines) == 1 and lines[0].split("#")[0].strip() == "contents: read"
    assert "timeout-minutes: 20" in job


PYTHON_CONFIG = {
    "changes_docs": ["docs/**", "**/*.md"],
    "changes_python_only": ["tools/**", "scripts/**"],
    "changes_unreal_inputs": ["tools/data/**", "docs/planning/**"],
    "python_tests": ["pytest -q"],
}


def test_ue_config_python_only_keys() -> None:
    raw = {
        **CHANGES_RAW,
        "changes": {"docs": ["docs/**"], "python_only": ["a/**"], "unreal_inputs": ["a/b/**"]},
    }
    config = ue_config.parse_config(raw)
    assert config["changes_python_only"] == ["a/**"]
    assert config["changes_unreal_inputs"] == ["a/b/**"]
    plain = ue_config.parse_config(CHANGES_RAW)
    assert "changes_python_only" not in plain and "changes_unreal_inputs" not in plain


@pytest.mark.parametrize("key", ["python_only", "unreal_inputs"])
@pytest.mark.parametrize("value", [[], [""], "a/**"])
def test_ue_config_rejects_invalid_python_only(key: str, value: Any) -> None:
    raw = {**CHANGES_RAW, "changes": {"docs": ["docs/**"], key: value}}
    with pytest.raises(ue_config.ConfigError, match=key):
        ue_config.parse_config(raw)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        pytest.param({"tools/a.py": "1"}, "docs_only=false unreal_skip=true", id="python"),
        pytest.param(
            {"tools/a.py": "1", "README.md": "y"}, "docs_only=false unreal_skip=true", id="mixed-docs"
        ),
        pytest.param({"README.md": "y"}, "docs_only=true unreal_skip=true", id="docs"),
        pytest.param({"tools/data/p.json": "1"}, "docs_only=false unreal_skip=false", id="input"),
        pytest.param({"tools/Data/p.json": "1"}, "docs_only=false unreal_skip=false", id="input-case"),
        pytest.param(
            {"docs/planning/f.md": "1"}, "docs_only=false unreal_skip=false", id="input-docs"
        ),
        pytest.param(
            {"tools/a.py": "1", "Source/B.cpp": "b"},
            "docs_only=false unreal_skip=false",
            id="with-code",
        ),
        pytest.param(
            {".github/config/ue.toml": "x"}, "docs_only=false unreal_skip=false", id="config"
        ),
    ],
)
def test_ue_changes_python_only(tmp_path: Path, change: dict[str, str], expected: str) -> None:
    assert _classify(tmp_path, change, PYTHON_CONFIG).split() == expected.split()


@pytest.mark.parametrize("drop", ["changes_python_only", "python_tests"])
def test_ue_changes_python_only_needs_list_and_tests(tmp_path: Path, drop: str) -> None:
    config = {key: value for key, value in PYTHON_CONFIG.items() if key != drop}
    result = _classify(tmp_path, {"tools/a.py": "1"}, config).split()
    assert result == ["docs_only=false", "unreal_skip=false"]


@pytest.mark.parametrize(
    ("config", "files", "mode"),
    [
        pytest.param(PYTHON_CONFIG, {"tools/a.py": "1"}, "none", id="python"),
        pytest.param(PYTHON_CONFIG, {".github/workflows/pr.yml": "1"}, "none", id="workflow"),
        pytest.param(PYTHON_CONFIG, {"tools/a.py": "1", "README.md": "y"}, "none", id="python-docs"),
        pytest.param(PYTHON_CONFIG, {"tools/data/p.json": "1"}, "dev", id="input"),
        pytest.param(PYTHON_CONFIG, {"docs/planning/f.md": "1"}, "dev", id="input-docs"),
        pytest.param(PYTHON_CONFIG, {"tools/a.py": "1", CODE: "2"}, "dev", id="with-code"),
        pytest.param(
            {
                "changes_docs": ["docs/**", "**/*.md"],
                "screens": {"baseline": "docs/ui/screens", "titles": "docs/ui/titles.json"},
            },
            {"docs/ui/screens/01.png": "p"},
            "dev",
            id="baseline-screen",
        ),
        pytest.param(
            {"changes_docs": ["docs/**"]},
            {"README.md": "y", ".github/workflows/pr.yml": "1"},
            "dev",
            id="docs-list-wins",
        ),
        pytest.param(
            {"changes_docs": ["docs/**", "**/*.md"]},
            {"README.md": "y", ".github/workflows/pr.yml": "1"},
            "none",
            id="md-and-workflow",
        ),
        pytest.param({"changes_docs": ["docs/**"]}, {"tools/a.py": "1"}, "dev", id="no-python-key"),
        pytest.param({}, {"README.md": "y"}, "none", id="no-changes-section"),
        pytest.param({}, {"tools/a.py": "1"}, "dev", id="no-changes-code"),
    ],
)
def test_ue_release_plan_uses_changes_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config: dict[str, Any],
    files: dict[str, str],
    mode: str,
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {CODE: CODE_TEXT}, "v0.1.0")
    _commit(tmp_path, files)
    monkeypatch.setenv("CONFIG_JSON", json.dumps(config))
    assert _plan_mode(tmp_path, monkeypatch, capsys) == mode


def test_ue_release_plan_summary_shows_compared_tag_and_first_code_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "app"
    _tagged_repo(repo, {CODE: CODE_TEXT})
    _commit(repo, {"README.md": "y", "Game/Source/B.cpp": "b"})
    monkeypatch.delenv("CONFIG_JSON", raising=False)
    summary = tmp_path / "summary.md"
    _plan(repo, monkeypatch, capsys, "--summary", str(summary))
    lines = summary.read_text(encoding="utf-8").splitlines()
    assert "- 비교 기준: `v0.1.0`" in lines
    assert "- 문서 밖 첫 변경: `Game/Source/B.cpp`" in lines


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param(
            {"REF": "refs/tags/v0.2.0", "LABEL": "0.2.0", "IS_RELEASE": "true"}, id="tag-push"
        ),
        pytest.param({"REF": "refs/heads/feature"}, id="other-branch"),
        pytest.param({"IS_RELEASE": "true"}, id="tagged-default-branch"),
    ],
)
def test_ue_release_plan_compares_only_for_dev_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    overrides: dict[str, str],
) -> None:
    repo = tmp_path / "app"
    _tagged_repo(repo, {CODE: CODE_TEXT})
    _commit(repo, {"Game/Source/B.cpp": "b"})
    summary = tmp_path / "summary.md"
    _plan(repo, monkeypatch, capsys, "--summary", str(summary), **overrides)
    text = summary.read_text(encoding="utf-8")
    assert "비교 기준" not in text and "문서 밖 첫 변경" not in text


def test_ue_ci_skips_unreal_for_python_only_and_release_passes_config() -> None:
    plan = _job("plan")
    assert "UNREAL_SKIP: ${{ steps.changes.outputs.unreal_skip }}" in plan
    release = (SCRIPTS_DIR.parent / ".github/workflows/ue-release.yml").read_text(encoding="utf-8")
    step = release.split("id: plan\n", 1)[1].split("- name:", 1)[0]
    assert "CONFIG_JSON: ${{ steps.cfg.outputs.config }}" in step


def test_ue_ci_asset_registry_cache_is_read_only() -> None:
    """PR 검사는 에셋 목록 캐시를 컨테이너 실행 전에 읽기만."""
    job = _job("test-win64")
    assert job.index("에셋 목록 캐시 읽기 복사") < job.index("& docker @dockerArgs")
    assert '$cfg.cache_enabled -and $env:CLEAN_CACHE -ne "true"' in job
    assert "robocopy $assetCache $assetDir " in job
    assert "robocopy $assetDir " not in job and "$assetNew" not in job


def test_ue_release_asset_registry_cache_saved_after_package_on_default_branch() -> None:
    """릴리스는 패키징 뒤 기본 브랜치에서만 .new 로 교체."""
    text = (SCRIPTS_DIR.parent / ".github/workflows/ue-release.yml").read_text(encoding="utf-8")
    package = text.index("& docker @pkgArgs")
    assert text.index("robocopy $assetCache $assetDir ") < package
    save = text.index("robocopy $assetDir $assetNew ")
    assert package < save
    guard = text[package:save].rsplit("if (", 1)[-1]
    assert "$cfg.cache_enabled" in guard
    assert '$env:REF_NAME -eq "refs/heads/$env:DEFAULT_BRANCH"' in guard
    assert "Move-Item -Path $assetNew -Destination $assetCache" in text[save:]


# test-win64 테스트 단계를 가짜 docker·uv 로 실행 (테스트와 화면 촬영 동시 실행)
FAKE_DOCKER = r"""
$a = @($args)
Add-Content -Path $env:FAKE_LOG -Value (ConvertTo-Json -Compress -InputObject $a) -Encoding utf8
if ($a[0] -eq 'rm') { exit 0 }
$name = $a[[array]::IndexOf($a, '--name') + 1]
$mount = @($a -like '*:C:\workspace')[0] -replace ':C:\\workspace$', ''
if ($name -like '*-test') {
  if ($env:FAKE_MODE -eq 'build-fail') { exit 5 }
  # 촬영이 표시 파일 없이 앞서가지 않는지 보려고 늦게 만듦
  Start-Sleep -Seconds 3
  New-Item -ItemType File -Force -Path (Join-Path $mount '.ue-ci-home\built') | Out-Null
  $state = if ($env:FAKE_MODE -eq 'test-fail') { 'Fail' } else { 'Success' }
  $report = "{""tests"":[{""state"":""$state""}]}"
  if ($env:FAKE_MODE -eq 'bad-report') { $report = '{"tests":' }
  Set-Content (Join-Path $mount 'TestResults\index.json') $report -Encoding utf8
  if ($env:FAKE_MODE -in 'test-fail', 'bad-report') {
    foreach ($i in 1..150) {
      if (Select-String -Path $env:FAKE_LOG -Pattern '-screens","-v' -Quiet) { break }
      Start-Sleep -Milliseconds 200
    }
  }
  exit 0
}
if (-not (Test-Path (Join-Path $env:GITHUB_WORKSPACE 'app\.ue-ci-home\built'))) { exit 99 }
Write-Host 'FAKE capture'
if ($env:FAKE_MODE -in 'test-fail', 'bad-report') { Start-Sleep -Seconds 120 }
exit [int]$env:FAKE_SHOT_CODE
"""
FAKE_UV = """
if ($args -contains 'engine-args') { '{"args":"x"}' }
exit 0
"""
TEST_STEP = "Win64 에디터 빌드 및 NullRHI 자동화 테스트 (PR 캐시 격리)"


def _run_block(job: str, step: str) -> str:
    """ue-ci.yml 한 step 의 run 블록."""
    body = _job(job).split(f"- name: {step}\n", 1)[1].split("        run: |\n", 1)[1]
    lines = []
    for line in body.splitlines():
        if line and not line.startswith(" " * 10):
            break
        lines.append(line[10:])
    return "\n".join(lines)


def _win64_step(
    tmp_path: Path, *, mode: str = "ok", shot_code: int = 0, **config: Any
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], dict[str, str]]:
    workspace, fake, runner_temp = tmp_path / "ws", tmp_path / "fake", tmp_path / "temp"
    app = workspace / "app"
    for name in (
        "Game/Source/A.cpp",
        "Game/Binaries/Win64/a.dll",
        "Game/Plugins/P/Binaries/Win64/p.dll",
        "Game/Plugins/P/Intermediate/p.obj",
        "Game/Intermediate/Build/a.obj",
        "Game/Intermediate/CachedAssetRegistry/c.bin",
        "Game/Saved/log.txt",
        ".git/HEAD",
        ".ue-local-ddc/d.bin",
    ):
        (app / name).parent.mkdir(parents=True, exist_ok=True)
        (app / name).write_text("x", encoding="utf-8")
    shutil.copytree(SCRIPTS_DIR, workspace / ".ue-workflows/scripts")
    fake.mkdir()
    runner_temp.mkdir()
    (fake / "docker.ps1").write_text(FAKE_DOCKER, encoding="utf-8-sig")
    (fake / "uv.ps1").write_text(FAKE_UV, encoding="utf-8-sig")
    script = tmp_path / "step.ps1"
    script.write_text(_run_block("test-win64", TEST_STEP), encoding="utf-8-sig")
    output = tmp_path / "output.txt"
    values = {
        "uproject": "Game/Game.uproject",
        "project_name": "Game",
        "configuration": "Development",
        "windows_cache_root": str(tmp_path / "cache"),
        "cache_ubt_win64": False,
        "cache_enabled": False,
        "cache_ddc": False,
        "test_filter": "X",
        "ci_run_tests": True,
        "screens": {"map": "/Game/M"},
    }
    env = {
        **os.environ,
        "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(tmp_path / "docker.log"),
        "FAKE_MODE": mode,
        "FAKE_SHOT_CODE": str(shot_code),
        "IMAGE": "image",
        "CONTAINER_BASE": "ue-1-1",
        "CONFIG_JSON": json.dumps({**values, **config}),
        "ENGINE_VER": "5.9",
        "REPO_NAME": "repo",
        "CLEAN_CACHE": "false",
        "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(runner_temp),
        "SCREENS_DIR": str(runner_temp / "ue-screens"),
    }
    # 백그라운드 촬영이 단계의 출력 파이프를 물려받으면 여기서 시간 초과
    done = subprocess.run(
        [str(shutil.which("pwsh")), "-NoProfile", "-File", str(script)],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=90,
    )
    log = tmp_path / "docker.log"
    calls = (
        [json.loads(line) for line in log.read_text(encoding="utf-8-sig").splitlines()]
        if log.exists()
        else []
    )
    pairs = output.read_text(encoding="utf-8-sig").splitlines() if output.exists() else []
    return done, calls, dict(pair.split("=", 1) for pair in pairs)


def _runs(calls: list[list[str]], suffix: str) -> list[list[str]]:
    return [call for call in calls if call[0] == "run" and call[3].endswith(suffix)]


needs_pwsh = pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("pwsh") is None,
    reason="Windows PowerShell 7 단계 스크립트",
)


@needs_pwsh
@pytest.mark.parametrize("shot_code", [0, 22, 23])
def test_ue_ci_win64_captures_screens_from_copy(tmp_path: Path, shot_code: int) -> None:
    done, calls, output = _win64_step(tmp_path, shot_code=shot_code)
    assert done.returncode == 0, done.stdout + done.stderr
    assert output == {"screens_code": str(shot_code)}
    assert "FAKE capture" in done.stdout
    (capture,) = _runs(calls, "-screens")
    copy = tmp_path / "temp/ue-screens/work"
    assert f"{copy}:C:\\workspace" in capture
    copied = {path.relative_to(copy).as_posix() for path in copy.rglob("*") if path.is_file()}
    assert copied == {
        "Game/Source/A.cpp",
        "Game/Binaries/Win64/a.dll",
        "Game/Plugins/P/Binaries/Win64/p.dll",
        "Game/Intermediate/CachedAssetRegistry/c.bin",
    }
    assert not (tmp_path / "temp/ue-screens-run.pid").exists()


@needs_pwsh
def test_ue_ci_win64_captures_screens_without_tests(tmp_path: Path) -> None:
    done, calls, output = _win64_step(tmp_path, ci_run_tests=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert output == {"screens_code": "0"} and len(_runs(calls, "-screens")) == 1


@needs_pwsh
def test_ue_ci_win64_build_failure_starts_no_capture(tmp_path: Path) -> None:
    done, calls, output = _win64_step(tmp_path, mode="build-fail")
    assert done.returncode == 5, done.stdout + done.stderr
    assert output == {} and _runs(calls, "-screens") == []
    assert not (tmp_path / "temp/ue-screens-run.pid").exists()


@needs_pwsh
@pytest.mark.parametrize("mode", ["test-fail", "bad-report"])
def test_ue_ci_win64_test_failure_stops_capture(tmp_path: Path, mode: str) -> None:
    done, calls, output = _win64_step(tmp_path, mode=mode)
    assert done.returncode == 0, done.stdout + done.stderr  # 판정은 다음 report 단계
    assert output == {}
    assert ["rm", "-f", "ue-1-1-screens"] in calls[calls.index(_runs(calls, "-screens")[0]) :]
    assert not (tmp_path / "temp/ue-screens-run.pid").exists()


@needs_pwsh
def test_ue_ci_win64_captures_screens_with_uproject_at_root(tmp_path: Path) -> None:
    done, _, output = _win64_step(tmp_path, uproject="Game.uproject")
    assert done.returncode == 0, done.stdout + done.stderr
    assert output == {"screens_code": "0"}, done.stdout


@needs_pwsh
def test_ue_ci_win64_without_screens_config(tmp_path: Path) -> None:
    done, calls, output = _win64_step(tmp_path, screens={"map": ""})
    assert done.returncode == 0, done.stdout + done.stderr
    assert output == {} and _runs(calls, "-screens") == []
    assert not (tmp_path / "temp/ue-screens").exists()


def test_ue_ci_win64_marks_build_and_cleans_screens_after_failure() -> None:
    job = _job("test-win64")
    mark = "New-Item -ItemType File -Force -Path 'C:\\workspace\\.ue-ci-home\\built'"
    assert mark in job
    # 컴파일 실패 검사 뒤에만 표시를 남김
    assert "-NoUBA; if (`$LASTEXITCODE -ne 0) { exit `$LASTEXITCODE }; $markCmd; $runTestsCmd" in job
    cleanup = job.split("- name: 촬영 컨테이너·캐시 사본 정리\n", 1)[1]
    condition = cleanup.splitlines()[0]
    assert "always()" in condition and "screens.map != ''" in condition
    assert "steps.screens.outcome" not in condition
    assert "ue-screens-run.pid" in cleanup and "\\work" in cleanup
