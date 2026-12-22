"""workflows-unreal 보조 스크립트 단위 테스트."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import ue_artifacts
import ue_config
import ue_init_repo
import ue_inject_version
import ue_release_plan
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


def test_ue_release_plan_rename_into_docs_is_code_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {CODE: CODE_TEXT}, "v0.1.0")
    (tmp_path / "docs").mkdir()
    _git(tmp_path, "mv", CODE, "docs/A.cpp")
    _commit(tmp_path, {})
    assert _plan_mode(tmp_path, monkeypatch, capsys) == "dev"


def _plan_mode(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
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
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert ue_release_plan.main(["--repo", str(repo)]) == 0
    return str(json.loads(capsys.readouterr().out)["mode"])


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
