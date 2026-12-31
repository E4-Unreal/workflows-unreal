"""workflows-unreal 보조 스크립트 단위 테스트."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import xml.etree.ElementTree as ET
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import ue_artifacts
import ue_changes
import ue_config
import ue_init_repo
import ue_inject_version
import ue_pr_pass
import ue_python_tests
import ue_release_notes
import ue_release_plan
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
        self.refuse_delete = False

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
        meta = dict((ExtraArgs or {}).get("Metadata", {}))
        self.objects.append({"Key": key, "Size": size, "Metadata": meta})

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

    def delete_objects(self, *, Bucket: str, Delete: dict[str, Any]) -> dict[str, Any]:
        keys = {item["Key"] for item in Delete["Objects"]}
        if self.refuse_delete:
            return {"Errors": [{"Key": key, "Code": "AccessDenied"} for key in sorted(keys)]}
        self.deleted.extend(sorted(keys))
        self.objects = [o for o in self.objects if o["Key"] not in keys]
        return {}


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
    assert cfg["release_pre_build_linux"] == ""
    assert cfg["release_pre_build_windows"] == ""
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
        ({"uproject": "A.uproject", "release": {"pre_build_linux": ""}}, "release.pre_build_linux"),
        (
            {"uproject": "A.uproject", "release": {"pre_build_linux": "   "}},
            "release.pre_build_linux",
        ),
        (
            {"uproject": "A.uproject", "release": {"pre_build_linux": 123}},
            "release.pre_build_linux",
        ),
        (
            {"uproject": "A.uproject", "release": {"pre_build_windows": ""}},
            "release.pre_build_windows",
        ),
        (
            {"uproject": "A.uproject", "release": {"pre_build_windows": "   "}},
            "release.pre_build_windows",
        ),
        (
            {"uproject": "A.uproject", "release": {"pre_build_windows": ["cmd"]}},
            "release.pre_build_windows",
        ),
        ({"uproject": "A.uproject", "release": {"keep_dev": 0}}, "양의 정수"),
        (
            {"uproject": "A.uproject", "release": {"configuration": "Debug"}},
            "configuration",
        ),
        ({"uproject": "A.uproject", "server": "Linux"}, r"\[server\]"),
        ({"uproject": "A.uproject", "server": {"unknown": 1}}, "허용되지 않은 키"),
        ({"uproject": "A.uproject", "server": {"targets": []}}, "server.targets"),
        ({"uproject": "A.uproject", "server": {"targets": ["Mac"]}}, "허용되지 않은 타겟"),
    ],
)
def test_ue_config_rejects_invalid(raw: dict[str, Any], match: str) -> None:
    with pytest.raises(ue_config.ConfigError, match=match):
        ue_config.parse_config(raw)


def test_ue_config_server_section(tmp_path: Path) -> None:
    cfg_default = ue_config.parse_config({"uproject": "Game/MyGame.uproject"})
    assert "server" not in cfg_default

    cfg_empty_tbl = ue_config.parse_config({"uproject": "Game/MyGame.uproject", "server": {}})
    assert cfg_empty_tbl["server"] == {"targets": ["Linux"]}

    cfg_both = ue_config.parse_config(
        {"uproject": "Game/MyGame.uproject", "server": {"targets": ["Linux", "Win64", "Linux"]}}
    )
    assert cfg_both["server"] == {"targets": ["Linux", "Win64"]}

    cfg_file = tmp_path / ".github" / "config" / "ue.toml"
    cfg_file.parent.mkdir(parents=True)
    cfg_file.write_text(
        'uproject = "Game/MyGame.uproject"\n\n[server]\ntargets = ["Linux"]\n',
        encoding="utf-8",
    )
    loaded = ue_config.load_config(tmp_path, check_uproject=False)
    assert loaded["server"] == {"targets": ["Linux"]}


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


CONSOLE_KEY = "prefix=game%2Fv0.1.0.dev2-gbbbbbbb%2F"
CONSOLE_API = "https://console.example/api/v1/buckets/unreal/objects/download?" + CONSOLE_KEY


@pytest.mark.parametrize("console", ["https://console.example", " https://console.example/\n"])
def test_ue_release_notes_console_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, console: str
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    output = tmp_path / "notes.md"
    args = ["--repo", NOTES_REPO, "--tag", TAG, "--sha", "HEADSHA", "--engine-version", "5.9"]
    args += ["--output", str(output), "--asset", *WIN_ASSET, "--asset", *LINUX_ASSET]
    args += ["--console-url", console, "--bucket", "unreal", "--key-prefix", f"game/{TAG}"]
    assert ue_release_notes.main(args) == 0
    notes = output.read_text(encoding="utf-8")
    assert f"- **Win64**: [Game.zip]({CONSOLE_API}Game.zip)\n  - SHA256: `{'a' * 64}`" in notes
    assert f"- **Linux**: [Game.tar.gz]({CONSOLE_API}Game.tar.gz)\n" in notes
    assert "https://s3/" not in notes
    assert "(https://console.example)에 로그인" in notes
    assert ue_artifacts._parse_release_sha256_map(notes) == {
        "Game.zip": "a" * 64,
        "Game.tar.gz": "b" * 64,
    }


def test_ue_release_notes_console_link_encodes_key() -> None:
    url = ue_release_notes.console_download_url("https://c", "unreal", "game/v1/내 게임+1&2.zip")
    assert url.endswith("?prefix=game%2Fv1%2F%EB%82%B4%20%EA%B2%8C%EC%9E%84%2B1%262.zip")


@pytest.mark.parametrize("missing", ["--bucket", "--key-prefix"])
def test_ue_release_notes_console_needs_location(tmp_path: Path, missing: str) -> None:
    options = {"--bucket": "unreal", "--key-prefix": "game/v1"}
    del options[missing]
    args = ["--repo", NOTES_REPO, "--tag", TAG, "--sha", "S", "--engine-version", "5.9"]
    args += ["--output", str(tmp_path / "n.md"), "--console-url", "https://c"]
    args += [item for pair in options.items() for item in pair]
    with pytest.raises(SystemExit) as exc:
        ue_release_notes.main(args)
    assert exc.value.code == 2


def _bash() -> str:
    """Windows 는 WSL 의 bash 대신 Git 에 든 bash."""
    if sys.platform == "win32":
        roots = Path(shutil.which("git") or "").resolve().parents
        bash = next((str(p) for r in roots if (p := r / "bin/bash.exe").is_file()), "")
    else:
        bash = shutil.which("bash") or ""
    if not bash:
        pytest.skip("bash 없음")
    return bash


def _publish(tmp_path: Path, *, mode: str = "dev", check_code: int = 0, **env: str) -> Any:
    """파일 확인·발행 단계의 셸을 그대로 실행. gh·uv 는 호출만 기록하고 본문 스크립트는 실물."""
    workflow = SCRIPTS_DIR.parent / ".github/workflows/ue-release.yml"
    steps = workflow.read_text(encoding="utf-8").split("\n  publish:\n")[1].split("      - name: ")
    script = ""
    for name in ("업로드 파일 확인", "GitHub Release 발행 및 개발판 자동 정리"):
        step = next(step for step in steps if step.startswith(f"{name}\n"))
        block = re.search(r"        run: \|\n((?: {10}.*\n|\n)+)", step)
        assert block
        script += re.sub(r"^ {10}", "", block[1], flags=re.MULTILINE)
    assert "${{" not in script

    tools = tmp_path / "tools"
    tools.mkdir()
    shutil.copytree(SCRIPTS_DIR, tmp_path / ".ue-workflows/scripts")
    shims = {
        "python3": f'exec "{Path(sys.executable).as_posix()}" "$@"',
        "uv": '(printf "uv "; printf "%q " "$@"; echo) >> calls.txt\n'
        f'case "$*" in *"ue_artifacts.py check"*) exit {check_code};; esac',
        "gh": 'echo "gh $*" >> calls.txt\n'
        'case "$1 $2" in "release view"|"api "*) exit 1;; esac\n'
        'while [ $# -gt 0 ]; do\n'
        '  if [ "$1" = "--notes-file" ]; then cp "$2" notes.md; fi\n  shift\ndone',
    }
    for name, body in shims.items():
        path = tools / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)
    (tmp_path / "step.sh").write_text(
        f'export PATH="$PWD/tools:$PATH"\n{script}', encoding="utf-8", newline="\n"
    )
    names = {
        "WIN": "Game-Win64.zip",
        "LIN": "Game-Linux.tar.gz",
        "LIN_SRV": "GameServer-Linux.tar.gz",
        "WIN_SRV": "GameServer-Win64.zip",
    }
    values = {f"{key}_FILE": name for key, name in names.items()}
    values |= {f"{key}_SHA": digit * 64 for key, digit in zip(names, "abcd", strict=True)}
    values |= {
        "REPO": NOTES_REPO,
        "REPO_NAME": "game",
        "SHA": "b" * 40,
        "MODE": mode,
        "TAG": TAG,
        "PREVIOUS_TAG": "",
        "ENGINE_VER": "5.9",
        "ENDPOINT": "https://s3.example/",
        "CONSOLE_URL": "",
        "BUCKET": "unreal",
        "SCREENS": "null",
        "KEEP_DEV": "5",
    }
    return subprocess.run(
        [_bash(), "-e", "step.sh"],
        cwd=tmp_path,
        env=os.environ | values | env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("console", ["", "https://console.example"])
def test_ue_release_publish_step_links(tmp_path: Path, console: str) -> None:
    result = _publish(tmp_path, CONSOLE_URL=console)
    assert result.returncode == 0, result.stderr
    prefix = CONSOLE_API if console else f"https://s3.example/unreal/game/{TAG}/"
    notes = (tmp_path / "notes.md").read_text("utf-8")
    links = dict(re.findall(r"\*\*(\w+)\*\*: \[.+?\]\((.+?)\)", notes))
    assert links == {
        "Win64": f"{prefix}Game-Win64.zip",
        "Linux": f"{prefix}Game-Linux.tar.gz",
        "LinuxServer": f"{prefix}GameServer-Linux.tar.gz",
        "Win64Server": f"{prefix}GameServer-Win64.zip",
    }
    calls = (tmp_path / "calls.txt").read_text("utf-8").splitlines()
    kinds = [" ".join(call.split()[:3]) for call in calls if not call.startswith("gh api")]
    assert kinds == [
        "uv run --script",
        "gh release view",
        "gh release create",
        "gh release upload",
        "uv run --script",
    ]
    check, prune = (
        ue_artifacts.build_parser().parse_args(shlex.split(call)[4:])
        for call in (calls[0], calls[-1])
    )
    assert (check.command, check.repo_name, check.label) == ("check", "game", TAG)
    assert sorted(check.file) == [
        "Game-Linux.tar.gz",
        "Game-Win64.zip",
        "GameServer-Linux.tar.gz",
        "GameServer-Win64.zip",
    ]
    assert (prune.command, prune.repo, prune.repo_name) == ("prune", NOTES_REPO, "game")
    assert (prune.bucket, prune.keep, prune.dry_run) == ("unreal", 5, False)


def test_ue_release_publish_checks_uploads_before_tagging() -> None:
    text = (SCRIPTS_DIR.parent / ".github/workflows/ue-release.yml").read_text(encoding="utf-8")
    names = re.findall(r"      - name: (.+)", text.split("\n  publish:\n")[1])
    assert names.index("업로드 파일 확인") < names.index("정식판 주석 태그 생성")


def test_ue_release_publish_step_skips_absent_targets(tmp_path: Path) -> None:
    result = _publish(tmp_path, mode="release", LIN_SRV_FILE="", WIN_SRV_FILE="", WIN_FILE="")
    assert result.returncode == 0, result.stderr
    assert "Server" not in (tmp_path / "notes.md").read_text("utf-8")
    calls = (tmp_path / "calls.txt").read_text("utf-8")
    assert "--file Game-Linux.tar.gz" in calls
    assert calls.count("--file") == 1
    assert "prune" not in calls


def test_ue_release_publish_step_stops_when_upload_is_gone(tmp_path: Path) -> None:
    result = _publish(tmp_path, check_code=1)
    assert result.returncode != 0
    assert "gh release" not in (tmp_path / "calls.txt").read_text("utf-8")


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


def _release_lines(*tags: str) -> str:
    """gh api --paginate 출력 대역: 릴리스마다 JSON 한 줄."""
    return "".join(
        json.dumps(
            {
                "tagName": tag,
                "isPrerelease": ".dev" in tag,
                "createdAt": "2026-12-01T00:00:00Z",
            }
        )
        + "\n"
        for tag in tags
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
        if args[0] == "api":
            return _release_lines("0.2.0.dev4-g1234567", "0.2.0.dev1-g0000001")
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
    assert "win_server_file" not in pr
    assert "linux_server_file" not in pr

    srv_archive = tmp_path / "SandboxServer-Linux-Shipping-0.2.0.dev4-g1234567.tar.gz"
    srv_archive.write_bytes(b"ue-server-data")
    srv_up = ue_artifacts.cmd_upload(
        Namespace(
            file=srv_archive,
            repo_name="repo",
            label="0.2.0.dev4-g1234567",
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=None,
        ),
        s3=s3,
    )
    lin_archive = tmp_path / "Sandbox-Linux-Shipping-0.2.0.dev4-g1234567.tar.gz"
    lin_archive.write_bytes(b"ue-linux-client-data")
    lin_up = ue_artifacts.cmd_upload(
        Namespace(
            file=lin_archive,
            repo_name="repo",
            label="0.2.0.dev4-g1234567",
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=None,
        ),
        s3=s3,
    )
    win_srv_archive = tmp_path / "SandboxServer-Win64-Shipping-0.2.0.dev4-g1234567.zip"
    win_srv_archive.write_bytes(b"ue-win-server-data")
    win_srv_up = ue_artifacts.cmd_upload(
        Namespace(
            file=win_srv_archive,
            repo_name="repo",
            label="0.2.0.dev4-g1234567",
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=None,
        ),
        s3=s3,
    )
    srv_out = tmp_path / "gh_srv_out.txt"
    pr_srv = ue_artifacts.cmd_promote(
        Namespace(
            repo="org/repo",
            repo_name="repo",
            dev_label="0.2.0.dev4-g1234567",
            release_tag="v0.2.0",
            expected_sha="1234567" + "0" * 33,
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=srv_out,
        ),
        s3=s3,
        gh_runner=fake_gh,
    )
    assert pr_srv["win_file"] == "Sandbox-Win64-Shipping-v0.2.0.zip"
    assert pr_srv["linux_file"] == "Sandbox-Linux-Shipping-v0.2.0.tar.gz"
    assert pr_srv["linux_sha"] == lin_up["sha256"]
    assert pr_srv["linux_server_file"] == "SandboxServer-Linux-Shipping-v0.2.0.tar.gz"
    assert pr_srv["linux_server_sha"] == srv_up["sha256"]
    assert pr_srv["win_server_file"] == "SandboxServer-Win64-Shipping-v0.2.0.zip"
    assert pr_srv["win_server_sha"] == win_srv_up["sha256"]
    out_lines = srv_out.read_text(encoding="utf-8").splitlines()
    assert f"linux_server_file={pr_srv['linux_server_file']}" in out_lines
    assert f"linux_server_sha={srv_up['sha256']}" in out_lines
    assert f"win_server_file={pr_srv['win_server_file']}" in out_lines
    assert f"win_server_sha={win_srv_up['sha256']}" in out_lines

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


PRUNE_NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def _stored(key: str, *, hours: float | None = 48, size: int = 10) -> dict[str, Any]:
    """PRUNE_NOW 기준 hours 시간 전에 올라간 객체 (None 이면 시각 없음)."""
    item: dict[str, Any] = {"Key": key, "Size": size}
    if hours is not None:
        item["LastModified"] = PRUNE_NOW - timedelta(hours=hours)
    return item


def _prune_repo(
    s3: _FakeS3, releases: str | Exception, calls: list[list[str]] | None = None, **options: Any
) -> dict[str, Any]:
    def gh(args: list[str]) -> str:
        if calls is not None:
            calls.append(args)
        if args[0] != "api":
            return ""
        assert "--paginate" in args
        if isinstance(releases, Exception):
            raise releases
        return releases

    values = {
        "repo": "org/repo",
        "repo_name": "repo",
        "endpoint": "https://example.invalid",
        "bucket": "unreal",
        "keep": 5,
        "dry_run": False,
    }
    return ue_artifacts.cmd_prune(
        Namespace(**(values | options)), s3=s3, gh_runner=gh, now=PRUNE_NOW
    )


def _prune_with_delete_errors(
    monkeypatch: pytest.MonkeyPatch, errors: list[str | None]
) -> tuple[list[list[str]], list[float]]:
    """삭제 호출마다 errors 를 차례로 내는 gh 로 개발판 1개 정리 (None 이면 성공)."""
    waits: list[float] = []
    monkeypatch.setattr(ue_artifacts, "sleep", waits.append)
    releases = _release_lines("v0.3.0.dev2-g2222222", "v0.3.0.dev1-g1111111")
    pending = iter(errors)
    deletes: list[list[str]] = []

    def gh(args: list[str]) -> str:
        if "--paginate" in args:
            return releases
        deletes.append(args)
        if (message := next(pending)) is not None:
            raise ue_artifacts.GhError(message)
        return ""

    ue_artifacts.cmd_prune(
        Namespace(
            repo="org/repo",
            repo_name="repo",
            endpoint="https://example.invalid",
            bucket="unreal",
            keep=1,
            dry_run=False,
        ),
        s3=_FakeS3([]),
        gh_runner=gh,
        now=PRUNE_NOW,
    )
    return deletes, waits


def test_prune_retries_transient_release_delete_error(monkeypatch: pytest.MonkeyPatch) -> None:
    deletes, waits = _prune_with_delete_errors(monkeypatch, ["HTTP 502", None])
    assert [args[:2] for args in deletes] == [["release", "delete"]] * 2
    assert len(waits) == 1


@pytest.mark.parametrize("tag_error", [None, "Reference does not exist (HTTP 422)"])
def test_prune_removes_leftover_tag_when_release_is_gone(
    monkeypatch: pytest.MonkeyPatch, tag_error: str | None
) -> None:
    deletes, _ = _prune_with_delete_errors(
        monkeypatch, ["HTTP 502", "release not found", tag_error]
    )
    assert deletes[-1][:3] == ["api", "-X", "DELETE"]
    assert deletes[-1][-1].endswith("/git/refs/tags/v0.3.0.dev1-g1111111")


def test_prune_reports_gh_message_after_last_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ue_artifacts.GhError, match="HTTP 403"):
        _prune_with_delete_errors(monkeypatch, ["HTTP 403"] * 3)


def test_run_gh_error_includes_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="HTTP 403: denied\n")
    monkeypatch.setattr(ue_artifacts, "run_command", lambda *_a, **_k: failed)
    with pytest.raises(ue_artifacts.GhError, match="HTTP 403: denied"):
        ue_artifacts._run_gh(["release", "delete", "v1"])


def test_ue_artifacts_prune_removes_only_orphan_dev_folders() -> None:
    kept = [
        "repo/0.1.0/formal.zip",  # 태그 v0.1.0 의 폴더. 정식판은 릴리스가 없어도 유지
        "repo/v0.2.0/formal.zip",
        "repo/v0.9.0/no-release.zip",
        "repo/v0.3.0.dev7-g7777777/live.zip",
        "repo/0.3.0.dev6-g6666666/live-old-tag.zip",  # 태그 dev-0.3.0.dev6-g6666666
        "repo/0.3.0.dev5-g5555555/live-v-tag.zip",  # 태그 v0.3.0.dev5-g5555555
        "repo/backup/unknown.zip",
        "repo/v0.3.0.dev1/no-sha.zip",
        "repo/loose.zip",
        "repo-2/v0.3.0.dev1-g1111111/other-repo.zip",
        "v0.3.0.dev1-g1111111/no-repo.zip",
    ]
    orphans = [
        "repo/0.3.0.dev2-g2222222/linux.tar.gz",
        "repo/v0.3.0.dev3-g3333333/linux.tar.gz",
        "repo/v0.3.0.dev3-g3333333/win.zip",
    ]
    s3 = _FakeS3([_stored(key) for key in kept + orphans])
    releases = _release_lines(
        "v0.1.0",
        "v0.2.0",
        "v0.3.0.dev7-g7777777",
        "dev-0.3.0.dev6-g6666666",
        "v0.3.0.dev5-g5555555",
    )

    dry = _prune_repo(s3, releases, dry_run=True)
    assert s3.deleted == []
    result = _prune_repo(s3, releases)
    assert dry["orphans"] == result["orphans"]
    assert sorted(s3.deleted) == orphans
    assert [item["Key"] for item in s3.objects] == kept
    assert (result["delete_count"], result["delete"]) == (0, [])
    assert result["orphans"] == {
        "delete_count": 2,
        "reclaimed_bytes": 30,
        "delete": [
            {"label": "0.3.0.dev2-g2222222", "s3_objects": 1, "size_bytes": 10},
            {"label": "v0.3.0.dev3-g3333333", "s3_objects": 2, "size_bytes": 20},
        ],
        "recent": [],
    }


@pytest.mark.parametrize(
    ("hours", "deleted"),
    [([24.1], True), ([24], True), ([23.9], False), ([48, 1], False), ([48, None], False)],
)
def test_ue_artifacts_prune_keeps_recent_orphans(
    hours: list[float | None], deleted: bool
) -> None:
    folder = "v0.3.0.dev3-g3333333"
    s3 = _FakeS3([_stored(f"repo/{folder}/{i}.zip", hours=h) for i, h in enumerate(hours)])
    orphans = _prune_repo(s3, "")["orphans"]
    assert (s3.objects == []) is deleted
    assert orphans["delete_count"] == int(deleted)
    assert orphans["recent"] == ([] if deleted else [folder])


def test_ue_artifacts_prune_separates_old_releases_from_orphans() -> None:
    """모의 실행에서는 초과 릴리스의 파일이 남아 있어도 릴리스 없는 폴더로 세지 않음."""
    tags = [f"v0.3.0.dev{n}-g{n}{n}{n}{n}{n}{n}{n}" for n in range(1, 4)]
    s3 = _FakeS3([_stored(f"repo/{tag}/a.zip") for tag in tags])
    result = _prune_repo(s3, _release_lines(*tags[1:]), keep=1, dry_run=True)
    assert [item["tag"] for item in result["delete"]] == [tags[1]]
    assert [item["label"] for item in result["orphans"]["delete"]] == [tags[0]]


@pytest.mark.parametrize(
    ("releases", "options", "error"),
    [
        (subprocess.CalledProcessError(1, "gh"), {}, subprocess.CalledProcessError),
        ("not json\n", {}, ValueError),
        ("", {"repo": "org/other"}, ValueError),
        ("", {"repo_name": ""}, ValueError),
        ("", {"repo": "", "repo_name": ""}, ValueError),
    ],
)
def test_ue_artifacts_prune_deletes_nothing_when_unsure(
    releases: str | Exception, options: dict[str, Any], error: type[Exception]
) -> None:
    s3 = _FakeS3([_stored("repo/v0.3.0.dev3-g3333333/a.zip")])
    with pytest.raises(error):
        _prune_repo(s3, releases, **options)
    assert s3.deleted == []


@pytest.mark.parametrize(
    "releases", ["", _release_lines("v0.3.0.dev3-g3333333", "v0.3.0.dev4-g4444444")]
)
def test_ue_artifacts_prune_reports_refused_deletes(releases: str) -> None:
    s3 = _FakeS3([_stored("repo/v0.3.0.dev3-g3333333/a.zip")])
    s3.refuse_delete = True
    calls: list[list[str]] = []
    with pytest.raises(OSError, match="AccessDenied"):
        _prune_repo(s3, releases, calls, keep=1)
    assert [args[0] for args in calls] == ["api"]  # 파일이 남으면 릴리스도 유지


def test_ue_artifacts_check_finds_missing_uploads() -> None:
    s3 = _FakeS3([_stored("repo/v0.3.0/Game.zip")])
    args = {"repo_name": "repo", "label": "v0.3.0", "endpoint": "", "bucket": "unreal"}
    assert ue_artifacts.cmd_check(Namespace(**args, file=["Game.zip"]), s3=s3)["ok"] is True
    with pytest.raises(FileNotFoundError, match="Game.tar.gz"):
        ue_artifacts.cmd_check(Namespace(**args, file=["Game.zip", "Game.tar.gz"]), s3=s3)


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
    assert "artifacts_console_url: ${{ vars.ARTIFACTS_CONSOLE_URL }}" in rel_yml
    assert created["optional_variables"] == ["ARTIFACTS_CONSOLE_URL"]
    pr_yml = (tmp_path / ".github" / "workflows" / "pr.yml").read_text(encoding="utf-8")
    assert "UE_CACHE_ACCESS_KEY: ${{ secrets.UE_CACHE_READ_ACCESS_KEY }}" in pr_yml
    assert "UE_CACHE_SECRET_KEY: ${{ secrets.UE_CACHE_READ_SECRET_KEY }}" in pr_yml
    assert "artifacts_endpoint: ${{ vars.ARTIFACTS_ENDPOINT }}" in pr_yml
    assert "UE_CACHE_WRITE" not in pr_yml
    assert {
        f"UE_CACHE_{role}_{kind}_KEY" for role in ("READ", "WRITE") for kind in ("ACCESS", "SECRET")
    } <= set(created["optional_secrets"])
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
    "filter": "GameScreens.",
    "baseline": "Test/Screenshots/L_Main",
    "titles": "Test/Screenshots/L_Main/titles.json",
}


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
        '"release_pre_build_linux":"","release_pre_build_windows":"",'
        '"configuration":"Shipping","keep_dev":5,"artifacts_bucket":"unreal",'
        '"linux_variant":"dev-slim","windows_variant":"dev-minimal","cache_enabled":true,'
        '"cache_ddc":true,"cache_ubt_linux":true,"cache_ubt_win64":true,"cache_ubt":true,'
        '"windows_cache_root":"D:\\\\ue-cache","runner_light":"arc-linux-low",'
        '"runner_linux":"arc-linux-xlarge","runner_windows":"vm-windows-xlarge"}\n'
    )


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
    endpoint: str = "",
) -> dict[str, Any]:
    output = tmp_path / "out.txt"
    output.unlink(missing_ok=True)
    monkeypatch.setenv("UE_TEST_CACHE_CONFIG", json.dumps({"screens": screens}))
    args = ["fresh", "--root", str(tmp_path / "cache"), "--repo-name", "game"]
    args += ["--repo", str(tmp_path / "app"), "--config-env", "UE_TEST_CACHE_CONFIG"]
    args += [f"--image-id={image}", "--github-output", str(output)]
    if endpoint:
        args.append(f"--endpoint={endpoint}")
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


SHARED_PREFIX = "screens-ddc/game/"
SHARED_LATEST = f"{SHARED_PREFIX}latest.json"
SHARED_KEY = "a" * 64
SHARED_ENDPOINT = "https://cache.example.invalid"
ACCESS_VALUE, SECRET_VALUE = "access-value-1", "secret-value-2"


class _SharedS3(_FakeS3):
    """본문까지 기억하는 공유 캐시 대역. fail 에 이름을 넣은 호출은 예외."""

    def __init__(self) -> None:
        super().__init__()
        self.bodies: dict[str, bytes] = {}
        self.fail: dict[str, Exception] = {}
        self.read: list[str] = []
        self.delete_errors: list[dict[str, str]] = []

    def _enter(self, call: str) -> None:
        if call in self.fail:
            raise self.fail[call]

    def store(self, key: str, body: bytes) -> None:
        self.objects = [item for item in self.objects if item["Key"] != key]
        stamp = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=len(self.bodies))
        self.objects.append({"Key": key, "Size": len(body), "LastModified": stamp})
        self.bodies[key] = body

    def upload_file(
        self,
        filename: str,
        bucket: str,
        key: str,
        ExtraArgs: dict[str, Any] | None = None,
        Config: Any = None,
    ) -> None:
        self._enter("upload_file")
        assert bucket == "ue-cache"
        self.store(key, Path(filename).read_bytes())

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        self._enter("put_object")
        self.store(Key, Body)

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._enter("get_object")
        self.read.append(Key)
        return {"Body": io.BytesIO(self.bodies[Key])}

    def delete_objects(self, *, Bucket: str, Delete: dict[str, Any]) -> dict[str, Any]:
        self._enter("delete_objects")
        if not self.delete_errors:
            super().delete_objects(Bucket=Bucket, Delete=Delete)
        return {"Errors": self.delete_errors}

    def names(self) -> set[str]:
        return {item["Key"] for item in self.objects}

    def latest(self) -> dict[str, Any]:
        return dict(json.loads(self.bodies[SHARED_LATEST]))


@pytest.fixture
def shared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _SharedS3:
    """키 두 개가 있는 환경과 공유 캐시 대역."""
    fake = _SharedS3()
    (tmp_path / "temp").mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "temp"))
    monkeypatch.setenv("UE_CACHE_ACCESS_KEY", ACCESS_VALUE)
    monkeypatch.setenv("UE_CACHE_SECRET_KEY", SECRET_VALUE)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setattr(ue_screens_cache, "make_client", lambda endpoint, **options: fake)
    return fake


def _shared_main(
    command: str, root: Path, work: Path, *extra: str, endpoint: str = SHARED_ENDPOINT
) -> int:
    args = [command, "--root", str(root), "--repo-name", "game", "--work", str(work)]
    return ue_screens_cache.main([*args, f"--endpoint={endpoint}", *extra])


def _shared_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: int, body: bytes = b"shared"
) -> int:
    """다른 러너(runner-a)에서 저장."""
    monkeypatch.setenv("GITHUB_RUN_ID", str(run))
    work = tmp_path / "save-work"
    (work / "Zen").mkdir(parents=True, exist_ok=True)
    (work / "Zen/a.bin").write_bytes(body)
    return _shared_main("save", tmp_path / "runner-a", work, f"--key={SHARED_KEY}")


def _local_cache(root: Path) -> None:
    current = root / "screens-ddc/game"
    current.mkdir(parents=True)
    (current / "local.bin").write_bytes(b"local")


def _files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_ue_screens_cache_shared_hit_on_other_runner(
    tmp_path: Path,
    shared: _SharedS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _shared_save(tmp_path, monkeypatch, 7) == 0
    name = f"{SHARED_PREFIX}{SHARED_KEY}-7-1.tar"
    assert json.loads(capsys.readouterr().out)["object"] == name
    latest = shared.latest()
    assert latest == {
        "object": name,
        "key": SHARED_KEY,
        "sha256": hashlib.sha256(shared.bodies[name]).hexdigest(),
        "bytes": 6,
        "saved_at": latest["saved_at"],
    }
    assert _files(tmp_path / "runner-a/screens-ddc/game") == {"Zen/a.bin": b"shared"}

    root, work = tmp_path / "runner-b", tmp_path / "work"
    _local_cache(root)
    before = _files(root)
    work.mkdir()
    (work / "stale.bin").write_bytes(b"stale")
    assert _shared_main("restore", root, work) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["hit"], result["source"], result["bytes"]) == (True, "shared", 6)
    assert _files(work) == {"Zen/a.bin": b"shared"}
    assert _files(root) == before
    assert list((tmp_path / "temp").iterdir()) == []


def _tar(name: str, body: bytes = b"evil") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:") as archive:
        good = tarfile.TarInfo("ok.bin")
        good.size = 2
        archive.addfile(good, io.BytesIO(b"ok"))
        info = tarfile.TarInfo(name)
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


def _break_shared(shared: _SharedS3, monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    from botocore.exceptions import ClientError

    latest = shared.latest()
    name = latest["object"]
    if damage == "connect":
        shared.fail["get_object"] = ConnectionError("refused")
    elif damage == "denied":
        error = {"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}
        shared.fail["get_object"] = ClientError(error, "GetObject")
    elif damage == "unexpected":
        shared.fail["get_object"] = RuntimeError("bug")
    elif damage == "hash":
        shared.bodies[name] = shared.bodies[name][:-1] + b"x"
    elif damage == "missing-tar":
        del shared.bodies[name]
    elif damage == "not-tar":
        shared.bodies[name] = b"not a tar"
        latest["sha256"] = hashlib.sha256(b"not a tar").hexdigest()
    elif damage == "traversal":
        shared.bodies[name] = _tar("../../escape.bin")
        latest["sha256"] = hashlib.sha256(shared.bodies[name]).hexdigest()
    elif damage == "no-boto3":

        def missing(endpoint: str, **options: Any) -> Any:
            raise ImportError("No module named 'boto3'")

        monkeypatch.setattr(ue_screens_cache, "make_client", missing)
    elif damage == "no-filter":
        monkeypatch.delattr(tarfile, "data_filter")
    elif damage == "timeout":
        ticks = iter(range(0, 100000, 100))
        monkeypatch.setattr(ue_screens_cache, "clock", lambda: float(next(ticks)))
    elif damage == "timeout-tar":
        # 묶음 첫 조각을 쓴 직후 마감 시각을 넘김
        reads = iter([0.0] * 6)
        monkeypatch.setattr(ue_screens_cache, "clock", lambda: next(reads, 1000.0))
    else:
        raise AssertionError(damage)
    shared.bodies[SHARED_LATEST] = json.dumps(latest).encode()


@pytest.mark.parametrize("local", [True, False], ids=["local", "no-local"])
@pytest.mark.parametrize(
    "damage",
    [
        "connect",
        "denied",
        "unexpected",
        "hash",
        "missing-tar",
        "not-tar",
        "traversal",
        "no-boto3",
        "no-filter",
        "timeout",
        "timeout-tar",
    ],
)
def test_ue_screens_cache_shared_failure_uses_local(
    tmp_path: Path,
    shared: _SharedS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damage: str,
    local: bool,
) -> None:
    assert _shared_save(tmp_path, monkeypatch, 7) == 0
    capsys.readouterr()
    _break_shared(shared, monkeypatch, damage)
    root, work = tmp_path / "runner-b", tmp_path / "work"
    if local:
        _local_cache(root)
    assert _shared_main("restore", root, work) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["source"] == ("local" if local else "none")
    assert "::warning" in captured.err
    assert _files(work) == ({"local.bin": b"local"} if local else {})
    assert list((tmp_path / "temp").iterdir()) == []
    assert not list(tmp_path.rglob("escape.bin"))


@pytest.mark.parametrize(
    "change",
    [
        {"object": "screens-ddc/other/a.tar"},
        {"object": "screens-ddc/game/../other/a.tar"},
        {"object": "screens-ddc/game/a.zip"},
        {"object": 1},
        {"key": "short"},
        {"sha256": "A" * 64},
        {"bytes": "6"},
        {"bytes": True},
        {"bytes": -1},
        {"saved_at": "now"},
        {"saved_at": float("nan")},
        {"saved_at": None},
    ],
    ids=str,
)
def test_ue_screens_cache_shared_latest_is_validated(
    tmp_path: Path,
    shared: _SharedS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, Any],
) -> None:
    assert _shared_save(tmp_path, monkeypatch, 7) == 0
    capsys.readouterr()
    shared.bodies[SHARED_LATEST] = json.dumps(shared.latest() | change).encode()
    assert _shared_main("restore", tmp_path / "runner-b", tmp_path / "work") == 0
    assert json.loads(capsys.readouterr().out)["source"] == "none"
    assert shared.read == [SHARED_LATEST]  # 묶음은 요청하지 않음


@pytest.mark.parametrize("body", [b"[]", b"{}", b"{", b"\xff", b" " * 70000 + b"{}"])
def test_ue_screens_cache_shared_latest_malformed(
    tmp_path: Path,
    shared: _SharedS3,
    capsys: pytest.CaptureFixture[str],
    body: bytes,
) -> None:
    shared.store(SHARED_LATEST, body)
    _local_cache(tmp_path / "runner-b")
    assert _shared_main("restore", tmp_path / "runner-b", tmp_path / "work") == 0
    assert json.loads(capsys.readouterr().out)["source"] == "local"


@pytest.mark.parametrize(("size", "source"), [(20 * 1024**3, "shared"), (20 * 1024**3 + 1, "none")])
def test_ue_screens_cache_shared_over_limit_starts_empty(
    tmp_path: Path,
    shared: _SharedS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    size: int,
    source: str,
) -> None:
    assert _shared_save(tmp_path, monkeypatch, 7) == 0
    shared.bodies[SHARED_LATEST] = json.dumps(shared.latest() | {"bytes": size}).encode()
    root, work = tmp_path / "runner-b", tmp_path / "work"
    _local_cache(root)
    capsys.readouterr()
    assert _shared_main("restore", root, work, "--fresh-if-large") == 0
    assert json.loads(capsys.readouterr().out)["source"] == source
    # 상한 초과면 묶음도 로컬 캐시도 쓰지 않음
    assert _files(work) == ({"Zen/a.bin": b"shared"} if source == "shared" else {})
    assert (len(shared.read) == 2) is (source == "shared")


@pytest.mark.parametrize("call", ["upload_file", "put_object"])
def test_ue_screens_cache_failed_upload_keeps_latest(
    tmp_path: Path,
    shared: _SharedS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    call: str,
) -> None:
    assert _shared_save(tmp_path, monkeypatch, 7) == 0
    before = shared.latest()
    shared.fail[call] = ConnectionError("reset")
    assert _shared_save(tmp_path, monkeypatch, 8, b"second") == 1
    assert "::error" in capsys.readouterr().err
    assert shared.latest() == before and before["object"] in shared.names()
    assert _files(tmp_path / "runner-a/screens-ddc/game") == {"Zen/a.bin": b"second"}
    assert list((tmp_path / "temp").iterdir()) == []


def test_ue_screens_cache_prunes_old_archives(
    tmp_path: Path, shared: _SharedS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    others = {"screens-ddc/game2/x.tar", "screens-ddc/other/x.tar", f"{SHARED_PREFIX}note.txt"}
    for name in others:
        shared.store(name, b"keep")
    for run in (1, 2, 3):
        assert _shared_save(tmp_path, monkeypatch, run) == 0
    archives = {f"{SHARED_PREFIX}{SHARED_KEY}-{run}-1.tar" for run in (2, 3)}
    assert shared.names() == others | archives | {SHARED_LATEST}

    # 서버 시각이 어긋나 방금 올린 묶음이 가장 오래돼 보여도 보호
    for item in shared.objects:
        item["LastModified"] += timedelta(days=30)
    assert _shared_save(tmp_path, monkeypatch, 4) == 0
    archives = {f"{SHARED_PREFIX}{SHARED_KEY}-{run}-1.tar" for run in (3, 4)}
    assert shared.names() == others | archives | {SHARED_LATEST}
    assert shared.latest()["object"] == f"{SHARED_PREFIX}{SHARED_KEY}-4-1.tar"


@pytest.mark.parametrize("partial", [True, False], ids=["reported", "raised"])
def test_ue_screens_cache_failed_prune_only_warns(
    tmp_path: Path,
    shared: _SharedS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    partial: bool,
) -> None:
    for run in (1, 2):
        assert _shared_save(tmp_path, monkeypatch, run) == 0
    assert "::warning" not in capsys.readouterr().err
    if partial:
        shared.delete_errors = [{"Key": "k", "Code": "AccessDenied"}]
    else:
        shared.fail["delete_objects"] = ConnectionError("reset")
    assert _shared_save(tmp_path, monkeypatch, 3) == 0
    assert "::warning" in capsys.readouterr().err
    assert shared.latest()["object"].endswith("-3-1.tar")


@pytest.mark.parametrize(
    ("access", "secret", "endpoint", "warned"),
    [
        ("", "", "", False),
        ("", "", SHARED_ENDPOINT, False),
        (ACCESS_VALUE, "", SHARED_ENDPOINT, True),
        ("", SECRET_VALUE, SHARED_ENDPOINT, True),
        ("", SECRET_VALUE, "", True),
        (ACCESS_VALUE, SECRET_VALUE, "", True),
    ],
    ids=["none", "endpoint-only", "access-only", "secret-only", "secret-alone", "no-endpoint"],
)
def test_ue_screens_cache_incomplete_shared_settings_stay_local(
    tmp_path: Path,
    shared: _SharedS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    access: str,
    secret: str,
    endpoint: str,
    warned: bool,
) -> None:
    monkeypatch.setenv("UE_CACHE_ACCESS_KEY", access)
    monkeypatch.setenv("UE_CACHE_SECRET_KEY", secret)
    root, work = tmp_path / "root", tmp_path / "work"
    _local_cache(root)
    assert _shared_main("restore", root, work, endpoint=endpoint) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["source"] == "local"
    assert ("::warning" in captured.err) is warned
    assert ACCESS_VALUE not in captured.err and SECRET_VALUE not in captured.err
    assert _shared_main("save", root, work, endpoint=endpoint) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"bytes", "seconds"}
    assert shared.read == [] and shared.names() == set()


@pytest.mark.parametrize("command", ["restore", "save"])
def test_ue_screens_cache_hides_keys_in_errors(
    tmp_path: Path,
    shared: _SharedS3,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    leak = ValueError(f"Invalid header value {ACCESS_VALUE}/{SECRET_VALUE}")
    shared.fail |= {"get_object": leak, "upload_file": leak}
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.bin").write_bytes(b"a")
    assert _shared_main(command, tmp_path / "root", work) == (command == "save")
    captured = capsys.readouterr()
    assert "Invalid header value" in captured.err
    text = captured.out + captured.err
    assert ACCESS_VALUE not in text and SECRET_VALUE not in text


def _publish_key(shared: _SharedS3, key: str, age_days: float = 0) -> None:
    record = {"object": f"{SHARED_PREFIX}x.tar", "key": key, "sha256": "b" * 64, "bytes": 1}
    record["saved_at"] = time.time() - age_days * 86400
    shared.store(SHARED_LATEST, json.dumps(record).encode())


@pytest.mark.parametrize(
    ("age_days", "same_key", "fresh"),
    [(0.1, True, True), (6.9, True, True), (7.1, True, False), (0.1, False, False)],
    ids=["same", "within", "expired", "changed"],
)
def test_ue_screens_cache_fresh_uses_shared_record(
    tmp_path: Path,
    shared: _SharedS3,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    age_days: float,
    same_key: bool,
    fresh: bool,
) -> None:
    """로컬 캐시가 없는 러너에서도 공유 기록만으로 판정."""
    _cache_app(tmp_path / "app")
    key = _fresh(tmp_path, capsys, monkeypatch, endpoint=SHARED_ENDPOINT)["key"]
    _publish_key(shared, key if same_key else "c" * 64, age_days)
    result = _fresh(tmp_path, capsys, monkeypatch, endpoint=SHARED_ENDPOINT)
    assert (result["fresh"], result["key"]) == (fresh, key)


def test_ue_screens_cache_fresh_shared_failure_refreshes(
    tmp_path: Path,
    shared: _SharedS3,
    cached_app: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """로컬 캐시가 최신이어도 공유 판정 실패는 갱신. 키는 저장에 쓰도록 유지."""
    local = _fresh(tmp_path, capsys, monkeypatch)
    assert local["fresh"] is True
    shared.fail["get_object"] = RuntimeError(f"bug {SECRET_VALUE}")
    result = _fresh(tmp_path, capsys, monkeypatch, endpoint=SHARED_ENDPOINT)
    assert (result["fresh"], result["key"]) == (False, local["key"])
    assert SECRET_VALUE not in result["reason"]


def test_ue_artifacts_client_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARTIFACTS_ACCESS_KEY", "artifact-id")
    monkeypatch.setenv("ARTIFACTS_SECRET_KEY", "artifact-secret")
    config = ue_artifacts._make_s3_client(SHARED_ENDPOINT).meta.config
    assert (config.connect_timeout, config.read_timeout) == (30, 300)
    assert config.retries["total_max_attempts"] == 4

    options: dict[str, Any] = {"access_envs": ("UE_TEST_ID",), "secret_envs": ("UE_TEST_SECRET",)}
    with pytest.raises(ValueError, match="UE_TEST_ID/UE_TEST_SECRET"):
        ue_artifacts._make_s3_client(SHARED_ENDPOINT, **options)
    monkeypatch.setenv("UE_TEST_ID", "cache-id")
    monkeypatch.setenv("UE_TEST_SECRET", "cache-secret")
    options |= {"connect_timeout": 5, "read_timeout": 30, "max_attempts": 2}
    config = ue_artifacts._make_s3_client(SHARED_ENDPOINT, **options).meta.config
    assert (config.connect_timeout, config.read_timeout) == (5, 30)
    assert config.retries["total_max_attempts"] == 3


@pytest.mark.parametrize(
    ("workflow", "steps"),
    [
        ("ue-ci.yml", ["화면 테스트 (CPU 렌더링)"]),
        (
            "ue-screens-cache.yml",
            ["셰이더 입력 키 비교", "에디터 빌드 및 화면 테스트", "셰이더 캐시 교체"],
        ),
    ],
)
def test_ue_screens_cache_keys_only_in_needed_steps(workflow: str, steps: list[str]) -> None:
    text = (SCRIPTS_DIR.parent / ".github/workflows" / workflow).read_text(encoding="utf-8")
    header, _, jobs = text.partition("\njobs:\n")
    assert re.search(r"artifacts_endpoint:\n(?: {8}.*\n)*? {8}required: false\n", header)
    for name in ("UE_CACHE_ACCESS_KEY", "UE_CACHE_SECRET_KEY"):
        assert f"      {name}:\n        required: false\n" in header
        blocks = [block for block in jobs.split("      - name: ") if f"secrets.{name}" in block]
        assert [block.splitlines()[0] for block in blocks] == steps


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 러너용 PowerShell 스크립트")
@pytest.mark.parametrize("cache_ddc", [True, False])
def test_ue_screens_run_retries_without_packages_and_drops_keys(
    tmp_path: Path, cache_ddc: bool
) -> None:
    """uv·docker 자리에 기록용 배치 파일을 두고 러너 스크립트를 실제로 실행."""
    tools, screens = tmp_path / "tools", tmp_path / "screens"
    tools.mkdir()
    calls, docker_env = tmp_path / "calls.txt", tmp_path / "docker-env.txt"
    summary = tmp_path / "summary.md"
    (tools / "uv.cmd").write_text(
        "@echo off\n"
        f'echo %*>>"{calls}"\n'
        'if "%2"=="--script" (\n'
        f'  echo x>"{screens}\\ddc\\partial.bin"\n'
        "  exit /b 2\n"
        ")\n"
        'echo {"hit": true, "bytes": 1073741824, "seconds": 1.5, "source": "local"}\n',
        encoding="ascii",
    )
    (tools / "docker.cmd").write_text(
        f'@echo off\nif "%1"=="run" set>"{docker_env}"\n', encoding="ascii"
    )
    config = {
        "screens": {"filter": "Game."},
        "cache_ddc": cache_ddc,
        "windows_cache_root": str(tmp_path / "cache"),
        "project_name": "Game",
        "uproject": "Game/Game.uproject",
    }
    env = {
        **os.environ,
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "CONFIG_JSON": json.dumps(config),
        "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_STEP_SUMMARY": str(summary),
        "SCREENS_DIR": str(screens),
        "REPO_NAME": "game",
        "IMAGE": "ue:test",
        "CONTAINER_BASE": "ue-1",
        "UE_CACHE_ENDPOINT": SHARED_ENDPOINT,
        "UE_CACHE_ACCESS_KEY": ACCESS_VALUE,
        "UE_CACHE_SECRET_KEY": SECRET_VALUE,
    }
    shell = "pwsh" if shutil.which("pwsh") else "powershell"  # 워크플로는 pwsh
    command = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
    done = subprocess.run(
        [*command, str(SCRIPTS_DIR / "ue_screens_run.ps1")],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    passed = docker_env.read_text(encoding="utf-8", errors="replace")
    assert "UE_SCREENS_PROJECT=" in passed
    assert "UE_CACHE_ACCESS_KEY" not in passed and "UE_CACHE_SECRET_KEY" not in passed
    assert not (screens / "ddc/partial.bin").exists()
    if not cache_ddc:
        assert not calls.exists()
        return
    first, second = calls.read_text(encoding="utf-8", errors="replace").splitlines()
    assert first.startswith("run --script ")
    assert second.startswith("run --no-project python ")
    for call in (first, second):
        assert f"--endpoint={SHARED_ENDPOINT}" in call
        assert ACCESS_VALUE not in call and SECRET_VALUE not in call
    assert "local" in summary.read_text(encoding="utf-8-sig")


def _workflow_step(name: str) -> str:
    """ue-screens-cache.yml 단계의 run 본문."""
    text = (SCRIPTS_DIR.parent / ".github/workflows/ue-screens-cache.yml").read_text(
        encoding="utf-8"
    )
    step = text.split(f"      - name: {name}\n", 1)[1].split("\n      - name: ", 1)[0]
    body = step.split("        run: |\n", 1)[1]
    return "\n".join(line.removeprefix(" " * 10) for line in body.splitlines())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 러너용 PowerShell 단계")
@pytest.mark.parametrize("output", [True, False], ids=["output", "empty"])
@pytest.mark.parametrize("keys", [True, False], ids=["shared", "local"])
@pytest.mark.parametrize(
    ("step", "command"), [("셰이더 입력 키 비교", "fresh"), ("셰이더 캐시 교체", "save")]
)
def test_ue_screens_cache_workflow_steps_run_script(
    tmp_path: Path, step: str, command: str, keys: bool, output: bool
) -> None:
    """단계 본문을 PowerShell 로 실행해 uv 인자와 빈 결과 처리 확인."""
    calls = tmp_path / "calls.txt"
    result = '{"fresh": false, "key": "k", "reason": "r", "bytes": 1, "seconds": 1}'
    fakes = f"""function docker {{ $global:LASTEXITCODE = 0; "sha256:1" }}
function uv {{
  $args | Out-File -FilePath '{calls}' -Encoding utf8
  $global:LASTEXITCODE = 0
  {f"'{result}'" if output else ""}
}}
"""
    script = tmp_path / "step.ps1"
    script.write_text(fakes + _workflow_step(step), encoding="utf-8-sig")
    env = {
        **os.environ,
        "IMAGE": "ue:test",
        "CACHE_ROOT": "D:/cache",
        "REPO_NAME": "game",
        "SCREENS_DIR": str(tmp_path),
        "CACHE_KEY": "k",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "UE_CACHE_ENDPOINT": SHARED_ENDPOINT if keys else "",
        "UE_CACHE_ACCESS_KEY": ACCESS_VALUE if keys else "",
        "UE_CACHE_SECRET_KEY": SECRET_VALUE if keys else "",
    }
    shell = "pwsh" if shutil.which("pwsh") else "powershell"
    done = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=120,
    )
    assert done.returncode == (0 if output else 1), done.stdout + done.stderr
    runner = ["--script"] if keys else ["--no-project", "--python", ">=3.11", "python"]
    expected = ["run", *runner, ".ue-workflows/scripts/ue_screens_cache.py", command]
    passed = calls.read_text(encoding="utf-8-sig").splitlines()
    assert passed[: len(expected)] == expected
    assert f"--endpoint={SHARED_ENDPOINT if keys else ''}" in passed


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


def _shot(name: str, folder: str = SCREENS["baseline"]) -> str:
    return f"{folder}/{name}/Windows/D3D12_SM6/Approved.png"


def _section(notes: str) -> str:
    return notes.partition("## 화면 비교\n\n")[2].partition("\n\n## ")[0]


def _blob(ref: str, path: str) -> str:
    return f"https://github.com/{NOTES_REPO}/blob/{ref}/{path}?raw=true"


def test_ue_release_notes_changed_screens(tmp_path: Path) -> None:
    repo, folder = tmp_path / "app", SCREENS["baseline"]
    titles = json.dumps({"01_main": "첫 | <화면>", "03_new": "새 창"}, ensure_ascii=False)
    before = _tagged_repo(
        repo,
        {
            _shot("01_main"): "a",
            _shot("02_same"): "a",
            _shot("04_gone"): "z",
            f"{folder}/02_same/Windows/D3D12_SM6/Approved.json": "1",
            SCREENS["titles"]: titles,
        },
    )
    shutil.rmtree(repo / folder / "04_gone")
    _commit(
        repo,
        {
            _shot("01_main"): "b",
            _shot("03_new"): "c",
            f"{folder}/README.md": "d",
            f"{folder}/05_deep/Approved.png": "e",
            # 그림이 같고 json 만 바뀐 장면은 바뀐 화면이 아님
            f"{folder}/02_same/Windows/D3D12_SM6/Approved.json": "2",
        },
    )
    extra = f"## 화면 비교\n**챔버**\n\n![이후]({IMAGE.format(ref='x', name='chamber')})"
    notes = _screen_notes(repo, {1: extra})
    head = _head(repo)
    chamber = IMAGE.format(ref=f"{1:040x}", name="chamber")
    assert _section(notes) == (
        "**첫 | &lt;화면>**\n\n| 이전 | 이후 |\n|---|---|\n"
        f"| ![이전]({_blob(before, _shot('01_main'))}) | ![이후]({_blob(head, _shot('01_main'))}) |\n\n"
        f"**새 창 (새 화면)**\n\n| 이후 |\n|---|\n| ![이후]({_blob(head, _shot('03_new'))}) |\n\n"
        "없어진 화면: 04_gone\n\n"
        f"**챔버 (#1)**\n\n![이후]({chamber})"
    )


def test_ue_release_notes_previous_jpg_folder_is_the_before_image(tmp_path: Path) -> None:
    """이전 판의 기준이 옛 JPG 폴더에만 있으면 그 판의 ue.toml 로 찾아 이전 화면으로 사용."""
    repo, folder = tmp_path / "app", SCREENS["baseline"]
    before = _tagged_repo(
        repo,
        {
            ".github/config/ue.toml": '[screens]\nbaseline = "docs/ui/screens"\n',
            "docs/ui/screens/01_main.jpg": "a",
            "docs/ui/screens/02_gone.jpg": "a",
        },
    )
    shutil.rmtree(repo / "docs")
    _commit(repo, {_shot("01_main"): "b", _shot("03_new"): "c", f"{folder}/titles.json": "{}"})
    head = _head(repo)
    source = ue_release_notes.ScreenSource(repo, SCREENS)
    changes = ue_release_notes.screen_changes(NOTES_REPO, "v0.1.0", head, source)
    assert changes.shown == 2
    assert "\n\n".join(changes.blocks) == (
        "**01_main**\n\n| 이전 | 이후 |\n|---|---|\n"
        f"| ![이전]({_blob(before, 'docs/ui/screens/01_main.jpg')}) "
        f"| ![이후]({_blob(head, _shot('01_main'))}) |\n\n"
        f"**03_new (새 화면)**\n\n| 이후 |\n|---|\n| ![이후]({_blob(head, _shot('03_new'))}) |\n\n"
        "없어진 화면: 02_gone"
    )


def test_ue_release_notes_legacy_config_compares_jpg(tmp_path: Path) -> None:
    """옛 형식 설정의 저장소는 지금처럼 JPG 폴더 비교."""
    repo = tmp_path / "app"
    _tagged_repo(repo, {"docs/ui/screens/01_main.jpg": "a"})
    _commit(repo, {"docs/ui/screens/01_main.jpg": "b"})
    source = {"baseline": "docs/ui/screens", "titles": "docs/ui/screens/titles.json"}
    changes = ue_release_notes.screen_changes(
        NOTES_REPO, "v0.1.0", _head(repo), ue_release_notes.ScreenSource(repo, source)
    )
    assert changes.shown == 1 and "01_main.jpg" in changes.blocks[0]


def test_ue_release_notes_screen_limit_and_first_baseline(tmp_path: Path) -> None:
    repo = tmp_path / "app"
    _tagged_repo(repo, {"README.md": "x"})
    first = {_shot(f"s{index:02}"): "a" for index in range(12)}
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


def test_ue_ci_merge_waits_for_server_builds() -> None:
    merge = _job("merge")
    condition = merge.split("    if: >-", 1)[1].split("    runs-on:", 1)[0]
    token = merge.split("id: app-token", 1)[1].split("uses:", 1)[0]
    gate = merge.split("id: gate", 1)[1].split("- name:", 1)[0]
    for job, var in (("build-linux-server", "LIN_SRV_RES"), ("build-win64-server", "WIN_SRV_RES")):
        assert re.search(rf"needs: \[[^\]]*\b{job}\b", merge)
        assert f"{var}: ${{{{ needs.{job}.result }}}}" in gate
        for result in ("failure", "cancelled"):
            assert f"needs.{job}.result == '{result}'" in condition
            assert f'"${var}" = "{result}"' in gate
        for status in ("success", "skipped"):
            assert f"needs.{job}.result == '{status}'" in token


def test_ue_artifacts_promote_handles_project_ending_with_server(tmp_path: Path) -> None:
    s3 = _FakeS3()
    for name, body in (
        ("MyServer-Win64-Shipping-0.2.0.dev1-g1234567.zip", b"client"),
        ("MyServerServer-Win64-Shipping-0.2.0.dev1-g1234567.zip", b"server"),
    ):
        path = tmp_path / name
        path.write_bytes(body)
        ue_artifacts.cmd_upload(
            Namespace(
                file=path,
                repo_name="repo",
                label="0.2.0.dev1-g1234567",
                endpoint="https://example.invalid",
                bucket="unreal",
                github_output=None,
            ),
            s3=s3,
        )

    def fake_gh(args: list[str]) -> str:
        return json.dumps(
            {
                "tagName": "0.2.0.dev1-g1234567",
                "targetCommitish": "1234567" + "0" * 33,
                "body": "",
            }
        )

    res = ue_artifacts.cmd_promote(
        Namespace(
            repo="org/repo",
            repo_name="repo",
            dev_label="0.2.0.dev1-g1234567",
            release_tag="v0.2.0",
            expected_sha="1234567" + "0" * 33,
            project_name="MyServer",
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=None,
        ),
        s3=s3,
        gh_runner=fake_gh,
    )
    assert res["win_file"] == "MyServer-Win64-Shipping-v0.2.0.zip"
    assert res["win_server_file"] == "MyServerServer-Win64-Shipping-v0.2.0.zip"

    # --project-name 없이 Server 로 끝나는 클라이언트 단일 파일도 오분류 금지
    s3_single = _FakeS3()
    single = tmp_path / "MyServer-Win64-Shipping-0.2.0.dev2-g1234567.zip"
    single.write_bytes(b"client-only")
    ue_artifacts.cmd_upload(
        Namespace(
            file=single,
            repo_name="repo",
            label="0.2.0.dev2-g1234567",
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=None,
        ),
        s3=s3_single,
    )
    res_single = ue_artifacts.cmd_promote(
        Namespace(
            repo="org/repo",
            repo_name="repo",
            dev_label="0.2.0.dev2-g1234567",
            release_tag="v0.2.0",
            expected_sha="1234567" + "0" * 33,
            endpoint="https://example.invalid",
            bucket="unreal",
            github_output=None,
        ),
        s3=s3_single,
        gh_runner=fake_gh,
    )
    assert res_single["win_file"] == "MyServer-Win64-Shipping-v0.2.0.zip"
    assert "win_server_file" not in res_single


def test_ue_release_prebuild_cache_isolated_between_client_and_server() -> None:
    text = (SCRIPTS_DIR.parent / ".github/workflows/ue-release.yml").read_text(encoding="utf-8")

    def release_job(name: str) -> str:
        body = text.split(f"\n  {name}:\n", 1)[1]
        return re.split(r"\n  [a-z0-9-]+:\n", body)[0]

    lin_client = release_job("build-test-package-linux")
    win_client = release_job("build-test-package-win64")
    lin_server = release_job("build-package-linux-server")
    win_server = release_job("build-package-win64-server")

    assert 'UE_PREBUILD_CACHE_DIR="/ue-ddc/prebuild/${REPO_NAME}"' in lin_client
    assert 'UE_PREBUILD_CACHE_DIR="${RUNNER_TEMP}/ue-prebuild-cache"' in lin_client
    assert "-server" not in lin_client.split("UE_PREBUILD_CACHE_DIR", 1)[1].splitlines()[0]
    assert 'Join-Path $env:WINDOWS_CACHE_ROOT "prebuild\\$env:REPO_NAME"' in win_client

    assert 'UE_PREBUILD_CACHE_DIR="/ue-ddc/prebuild/${REPO_NAME}-server"' in lin_server
    assert 'UE_PREBUILD_CACHE_DIR="${RUNNER_TEMP}/ue-prebuild-cache-server"' in lin_server
    assert 'Join-Path $env:WINDOWS_CACHE_ROOT "prebuild\\$env:REPO_NAME-server"' in win_server


def test_ue_ci_python_job_has_no_secrets() -> None:
    job = _job("test-python")
    # 예외는 [dvc] 읽기 키뿐이며 PR 명령보다 앞선 내려받기 단계에만 전달
    steps = job.split("      - name: ")
    [pull] = [step for step in steps if "secrets." in step]
    assert pull.startswith("DVC 에셋 내려받기")
    assert re.findall(r"secrets\.(\w+)", pull) == ["DVC_ACCESS_KEY", "DVC_SECRET_KEY"]
    assert steps.index(pull) < next(i for i, step in enumerate(steps) if step.startswith("Python 테스트"))
    assert "token:" not in job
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


def test_ue_config_release_pre_build_hooks() -> None:
    default_cfg = ue_config.parse_config({"uproject": "A.uproject"})
    assert default_cfg["release_pre_build_linux"] == ""
    assert default_cfg["release_pre_build_windows"] == ""

    custom_cfg = ue_config.parse_config(
        {
            "uproject": "A.uproject",
            "release": {
                "pre_build_linux": "  python3 tools/bundle.py --platform Linux  ",
                "pre_build_windows": "uv run --script tools/bundle.py --platform Win64",
            },
        }
    )
    assert custom_cfg["release_pre_build_linux"] == "python3 tools/bundle.py --platform Linux"
    assert (
        custom_cfg["release_pre_build_windows"]
        == "uv run --script tools/bundle.py --platform Win64"
    )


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


PASS_HEAD = "a" * 40
PASS_BASE = "b" * 40
PASS_WF = "c" * 40
PASS_URL = "https://github.com/E4-Unreal/game/actions/runs/1"
PASS_NOW = datetime(2026, 12, 31, tzinfo=UTC)


class _Response(io.BytesIO):
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class _StatusApi:
    """커밋 상태 API 대역. 요청을 모으고 정해 둔 본문이나 오류를 반환."""

    def __init__(self, body: Any = None, error: Exception | None = None) -> None:
        self.body, self.error = [] if body is None else body, error
        self.requests: list[Any] = []

    def __call__(self, request: Any, timeout: float) -> _Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        raw = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()
        return _Response(raw)


def _verified(**changes: Any) -> dict[str, Any]:
    status = {
        "context": "ci-verified",
        "state": "success",
        "description": f"base={PASS_BASE} wf={PASS_WF}",
        "target_url": PASS_URL,
        "created_at": "2026-12-30T00:00:00Z",
        "creator": {"login": "github-actions[bot]"},
    }
    return {**status, **changes}


def _queue(description: str, state: str = "failure") -> dict[str, Any]:
    return {"context": "merge-queue", "state": state, "description": description}


def _pass_argv(command: str, *extra: str) -> list[str]:
    return [
        command,
        "--repo", "E4-Unreal/game",
        "--head", PASS_HEAD,
        "--base", PASS_BASE,
        "--workflow-sha", PASS_WF,
        *extra,
    ]


def _pass_check(
    api: _StatusApi, capsys: pytest.CaptureFixture[str], *extra: str
) -> dict[str, Any]:
    assert ue_pr_pass.main(_pass_argv("check", *extra), opener=api, now=PASS_NOW) == 0
    return json.loads(capsys.readouterr().out)


def test_ue_pr_pass_hit_writes_outputs_and_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "secret-token")
    api = _StatusApi([_verified()])
    out, md = tmp_path / "out.txt", tmp_path / "summary.md"
    result = _pass_check(api, capsys, "--github-output", str(out), "--summary", str(md))
    assert result["hit"] is True
    assert out.read_text(encoding="utf-8").splitlines() == ["hit=true", f"run_url={PASS_URL}"]
    assert PASS_URL in md.read_text(encoding="utf-8")
    [request] = api.requests
    assert f"/repos/E4-Unreal/game/commits/{PASS_HEAD}/statuses" in request.full_url
    assert request.get_header("Authorization") == "Bearer secret-token"


@pytest.mark.parametrize(
    "statuses",
    [
        [],
        [_queue(f"cancelled base={PASS_BASE}")],
        [_verified(state="failure")],
        [_verified(description=f"base={'d' * 40} wf={PASS_WF}")],
        [_verified(description=f"base={PASS_BASE} wf={'d' * 40}")],
        [_verified(description="base=b wf=c")],
        [_verified(created_at="2026-12-23T23:59:59Z")],
        [_verified(created_at="어제")],
        [_verified(created_at=None)],
        [_verified(creator={"login": "someone"})],
        [_verified(creator=None)],
        [_verified(target_url="javascript:alert(1)")],
        [_verified(state="failure"), _verified()],
        [_queue(f"failed base={PASS_BASE} 검사 실패"), _verified()],
        [_queue(f"failed base={PASS_BASE[:7]} 검사 실패", "error"), _verified()],
    ],
)
def test_ue_pr_pass_misses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], statuses: list[dict[str, Any]]
) -> None:
    out, md = tmp_path / "out.txt", tmp_path / "summary.md"
    api = _StatusApi(statuses)
    result = _pass_check(api, capsys, "--github-output", str(out), "--summary", str(md))
    assert result["hit"] is False
    assert out.read_text(encoding="utf-8").splitlines() == ["hit=false", "run_url="]
    assert not md.exists()


@pytest.mark.parametrize(
    "statuses",
    [
        [_verified(), _queue(f"failed base={PASS_BASE} 검사 실패")],
        [_queue(f"failed base={'d' * 40} 검사 실패"), _verified()],
        [_queue(f"cancelled base={PASS_BASE} 취소·시간 초과"), _verified()],
        [_queue(f"merge-failed base={PASS_BASE} 병합 거절"), _verified()],
        [_verified(created_at="2026-12-24T00:00:00Z")],
    ],
)
def test_ue_pr_pass_hit_despite_unrelated_statuses(
    capsys: pytest.CaptureFixture[str], statuses: list[dict[str, Any]]
) -> None:
    assert _pass_check(_StatusApi(statuses), capsys)["hit"] is True


def test_ue_pr_pass_force_skips_lookup(capsys: pytest.CaptureFixture[str]) -> None:
    api = _StatusApi([_verified()])
    assert _pass_check(api, capsys, "--force", "true")["hit"] is False
    assert api.requests == []


@pytest.mark.parametrize(
    "api",
    [
        _StatusApi(error=OSError("연결 거부")),
        _StatusApi(error=TimeoutError()),
        _StatusApi(b"<html>"),
        _StatusApi({"message": "Not Found"}),
        _StatusApi(["x"]),
    ],
)
def test_ue_pr_pass_api_error_is_warning_and_miss(
    capsys: pytest.CaptureFixture[str], api: _StatusApi
) -> None:
    assert ue_pr_pass.main(_pass_argv("check"), opener=api, now=PASS_NOW) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["hit"] is False
    assert "::warning" in captured.err


def test_ue_pr_pass_record_then_check(capsys: pytest.CaptureFixture[str]) -> None:
    api = _StatusApi({})
    argv = _pass_argv("record", "--run-url", PASS_URL)
    assert ue_pr_pass.main(argv, opener=api, now=PASS_NOW) == 0
    assert json.loads(capsys.readouterr().out)["recorded"] is True
    [request] = api.requests
    assert request.get_method() == "POST"
    assert request.full_url.endswith(f"/repos/E4-Unreal/game/statuses/{PASS_HEAD}")
    body = json.loads(request.data)
    assert len(body["description"]) <= 140
    stored = _verified(**body)
    assert _pass_check(_StatusApi([stored]), capsys)["hit"] is True


def test_ue_pr_pass_record_failure_is_only_warning(capsys: pytest.CaptureFixture[str]) -> None:
    api = _StatusApi(error=OSError("403"))
    argv = _pass_argv("record", "--run-url", PASS_URL)
    assert ue_pr_pass.main(argv, opener=api, now=PASS_NOW) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["recorded"] is False
    assert "::warning" in captured.err


@pytest.mark.parametrize("flag", ["--head", "--base", "--workflow-sha"])
def test_ue_pr_pass_rejects_bad_sha(flag: str) -> None:
    argv = _pass_argv("check")
    argv[argv.index(flag) + 1] = ""
    with pytest.raises(SystemExit) as exc:
        ue_pr_pass.main(argv, opener=_StatusApi(), now=PASS_NOW)
    assert exc.value.code == 2


def test_ue_ci_plan_skips_checks_when_already_passed() -> None:
    plan = _job("plan")
    assert "statuses: read" in plan
    steps = re.split(r"\n      - name: ", plan.split("\n    steps:", 1)[1])[1:]
    names = [step.split("\n", 1)[0] for step in steps]
    reuse = next(i for i, step in enumerate(steps) if "id: reuse" in step)
    assert names[:reuse] == ["공용 스크립트 체크아웃", "공용 워크플로 커밋 확인"]
    assert "if: ${{ needs.prepare.result == 'success' }}" in steps[reuse]
    assert "continue-on-error: true" in steps[reuse]
    for source in ("inputs.run_windows_test", "inputs.clean_cache", "github.run_attempt > 1"):
        assert source in steps[reuse]
    for step in steps[reuse + 1 :]:
        assert "if: ${{ steps.reuse.outputs.hit != 'true' }}" in step
    assert "reused: ${{ steps.reuse.outputs.hit }}" in plan
    assert "workflow_sha: ${{ steps.tools.outputs.workflow_sha }}" in plan
    assert "fromJSON(steps.cfg.outputs.config)." not in plan


def test_ue_ci_record_pass_only_after_checked_draft() -> None:
    record = _job("record-pass")
    condition = record.split("    if: >-", 1)[1].split("    runs-on:", 1)[0]
    jobs = ("test-linux", "test-win64", "test-python", "build-linux-server", "build-win64-server")
    for job in jobs:
        assert re.search(rf"needs: \[[^\]]*\b{job}\b", record)
        for status in ("success", "skipped"):
            assert f"needs.{job}.result == '{status}'" in condition
    for part in (
        "!cancelled()",
        "needs.prepare.result == 'success'",
        "needs.prepare.outputs.draft == 'true'",
        "needs.plan.result == 'success'",
        "needs.plan.outputs.reused != 'true'",
    ):
        assert part in condition
    assert "statuses: write" in record
    assert "timeout-minutes: 5" in record
    assert "concurrency:" not in record
    assert "record-pass" not in _job("merge")
