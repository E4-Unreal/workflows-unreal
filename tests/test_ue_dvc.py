"""ue.toml [dvc] 설정, 내려받기 CLI, 워크플로 단계 검사."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ue_config
import ue_dvc_pull

ENDPOINT = "https://s3.example.com"
KEYS = {"DVC_ACCESS_KEY": "reader", "DVC_SECRET_KEY": "s3cr3t-value"}
CONFIG = "[core]\n    remote = storage\n['remote \"storage\"']\n    url = s3://dvc/game\n"


@pytest.mark.parametrize("section", [{}, {"enabled": False}, {"targets": ["Game/Content"]}])
def test_disabled_dvc_adds_no_output(section: dict[str, Any]) -> None:
    raw = {"uproject": "A.uproject"}
    assert ue_config.parse_config({**raw, "dvc": section}) == ue_config.parse_config(raw)


def test_enabled_dvc_outputs_targets() -> None:
    raw = {"uproject": "A.uproject", "dvc": {"enabled": True, "targets": ["Game/Content", "out"]}}
    assert ue_config.parse_config(raw)["dvc_targets"] == ["Game/Content", "out"]


@pytest.mark.parametrize(
    "dvc",
    [
        {"enabled": True},
        {"enabled": True, "targets": []},
        {"enabled": "yes"},
        {"enabled": True, "targets": "Content"},
        {"enabled": True, "targets": ["/abs"]},
        {"enabled": True, "targets": ["C:/abs"]},
        {"enabled": True, "targets": ["a/../b"]},
        {"enabled": True, "targets": [".."]},
        {"enabled": True, "targets": ["-R"]},
        {"enabled": True, "targets": ["a/--remote"]},
        {"enabled": True, "targets": ["a\\b"]},
        {"enabled": False, "targets": [".."]},
        {"enabled": True, "targets": ["a"], "url": "s3://x"},
    ],
)
def test_dvc_section_rejects_invalid(dvc: dict[str, Any]) -> None:
    with pytest.raises(ue_config.ConfigError, match="dvc"):
        ue_config.parse_config({"uproject": "A.uproject", "dvc": dvc})


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(ue_dvc_pull, "find_uv", lambda: "uv")
    root = tmp_path / "app"
    (root / ".dvc").mkdir(parents=True)
    (root / ".dvc/config").write_text(CONFIG, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True, timeout=60)
    return root


def _track(repo: Path, rel: str, text: str) -> None:
    (repo / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", rel], check=True, timeout=60)


class _Runner:
    def __init__(self, repo: Path, code: int = 0) -> None:
        self.repo, self.code = repo, code
        self.calls: list[tuple[list[str], dict[str, str], str]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> None:
        config = (self.repo / ".dvc/config").read_text(encoding="utf-8")
        assert not (self.repo / ".dvc/config.local").exists()
        self.calls.append((command, kwargs["env"], config))
        if self.code:
            raise subprocess.CalledProcessError(self.code, command)


def test_pull_replaces_untrusted_config_and_restores(repo: Path) -> None:
    hostile = CONFIG + "    endpointurl = http://evil.example\n    profile = evil\n"
    (repo / ".dvc/config").write_text(hostile, encoding="utf-8")
    local = "['remote \"storage\"']\n    endpointurl = http://evil.example\n"
    (repo / ".dvc/config.local").write_text(local, encoding="utf-8")
    runner = _Runner(repo)

    environ = {**KEYS, "AWS_PROFILE": "leftover", "PATH": "x"}
    ue_dvc_pull.pull(repo, ["Game/Content", "out"], ENDPOINT, environ, run=runner)

    [(command, env, config)] = runner.calls
    assert command[-5:] == ["pull", "--recursive", "--", "Game/Content", "out"]
    assert "dvc[s3]==3.67.1" in command
    assert "evil" not in config
    assert f"endpointurl = {ENDPOINT}" in config
    assert "url = s3://dvc/game" in config
    assert env["AWS_ACCESS_KEY_ID"] == "reader"
    assert env["AWS_SECRET_ACCESS_KEY"] == "s3cr3t-value"
    assert env["DVC_NO_ANALYTICS"] == "1"
    assert not {"AWS_PROFILE", "DVC_ACCESS_KEY", "DVC_SECRET_KEY"} & set(env)
    assert not any("s3cr3t" in part for part in command)
    assert (repo / ".dvc/config").read_text(encoding="utf-8") == hostile
    assert (repo / ".dvc/config.local").read_text(encoding="utf-8") == local


def test_pull_failure_restores_config(repo: Path) -> None:
    with pytest.raises(ue_dvc_pull.DvcPullError, match="종료 코드 255"):
        ue_dvc_pull.pull(repo, ["a"], ENDPOINT, KEYS, run=_Runner(repo, code=255))
    assert (repo / ".dvc/config").read_text(encoding="utf-8") == CONFIG
    assert not (repo / ".dvc/config.local").exists()


@pytest.mark.parametrize("absent", ["DVC_ACCESS_KEY", "DVC_SECRET_KEY"])
def test_pull_without_secret_fails(repo: Path, absent: str) -> None:
    runner = _Runner(repo)
    environ = {**KEYS, absent: ""}
    with pytest.raises(ue_dvc_pull.DvcPullError, match=f"{absent} 없음"):
        ue_dvc_pull.pull(repo, ["a"], ENDPOINT, environ, run=runner)
    assert not runner.calls


@pytest.mark.parametrize("endpoint", ["", "s3.example.com", "https://a\n    profile = x"])
def test_pull_rejects_bad_endpoint(repo: Path, endpoint: str) -> None:
    with pytest.raises(ue_dvc_pull.DvcPullError, match="artifacts_endpoint"):
        ue_dvc_pull.pull(repo, ["a"], endpoint, KEYS, run=_Runner(repo))


@pytest.mark.parametrize(
    "config",
    [
        "",
        "[core]\n    remote = storage\n",
        CONFIG.replace("s3://dvc/game", "http://evil.example/x"),
        CONFIG.replace("s3://dvc/game", "../store"),
        "not an ini",
    ],
)
def test_pull_rejects_bad_remote(repo: Path, config: str) -> None:
    (repo / ".dvc/config").write_text(config, encoding="utf-8")
    runner = _Runner(repo)
    with pytest.raises(ue_dvc_pull.DvcPullError, match="config"):
        ue_dvc_pull.pull(repo, ["a"], ENDPOINT, KEYS, run=runner)
    assert not runner.calls


@pytest.mark.parametrize(
    "text",
    [
        "deps:\n- path: x\n  repo:\n    url: https://evil.example/r.git\nouts:\n- path: x\n",
        "{deps: [{path: 's3://other/x'}], outs: [{path: x}]}\n",
    ],
)
def test_pull_rejects_import_files(repo: Path, text: str) -> None:
    _track(repo, "x.dvc", text)
    runner = _Runner(repo)
    with pytest.raises(ue_dvc_pull.DvcPullError, match="x.dvc 거부"):
        ue_dvc_pull.pull(repo, ["x.dvc"], ENDPOINT, KEYS, run=runner)
    assert not runner.calls


def test_main_reports_missing_secret(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CONFIG_JSON", json.dumps({"dvc_targets": ["a"]}))
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    args = ["--repo", str(repo), "--config-env", "CONFIG_JSON", "--endpoint", ENDPOINT]
    assert ue_dvc_pull.main(args) == 1
    assert "DVC_ACCESS_KEY, DVC_SECRET_KEY 없음" in capsys.readouterr().err


def _pull_steps() -> list[tuple[str, str, str]]:
    """(워크플로, job, step 본문) 목록."""
    found = []
    for name in ("ue-ci.yml", "ue-release.yml", "ue-screens-cache.yml"):
        text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        job = ""
        for part in re.split(r"(?m)^(?=  [a-z0-9-]+:$|      - name: )", text):
            if header := re.match(r"  ([a-z0-9-]+):$", part, re.MULTILINE):
                job = header[1]
            elif part.startswith("      - name: DVC 에셋 내려받기"):
                found.append((name, job, part))
    return found


def test_workflows_pull_in_every_asset_job_with_step_scoped_keys() -> None:
    steps = _pull_steps()
    assert [(name, job) for name, job, _ in steps] == [
        ("ue-ci.yml", "test-linux"),
        ("ue-ci.yml", "test-win64"),
        ("ue-ci.yml", "test-python"),
        ("ue-ci.yml", "build-linux-server"),
        ("ue-ci.yml", "build-win64-server"),
        ("ue-release.yml", "build-test-package-linux"),
        ("ue-release.yml", "build-test-package-win64"),
        ("ue-release.yml", "build-package-linux-server"),
        ("ue-release.yml", "build-package-win64-server"),
        ("ue-screens-cache.yml", "screens-cache"),
    ]
    for _, _, step in steps:
        assert "dvc_targets" in step
        assert "DVC_ENDPOINT: ${{ inputs.artifacts_endpoint }}" in step
    for name in ("ue-ci.yml", "ue-release.yml", "ue-screens-cache.yml"):
        text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        used = sum(body.count("secrets.DVC_") for workflow, _, body in steps if workflow == name)
        assert text.count("secrets.DVC_") == used


@pytest.mark.parametrize("name", ["ue-ci.yml", "ue-release.yml", "ue-screens-cache.yml"])
def test_dvc_secrets_are_optional(name: str) -> None:
    header = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8").partition("\njobs:")[0]
    for key in KEYS:
        assert f"      {key}:\n        required: false\n" in header


def test_pull_without_dvc_dir_fails(tmp_path: Path) -> None:
    with pytest.raises(ue_dvc_pull.DvcPullError, match=".dvc 폴더 없음"):
        ue_dvc_pull.pull(tmp_path, ["a"], ENDPOINT, KEYS)
