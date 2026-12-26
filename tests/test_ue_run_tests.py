"""ue_run_tests.py 와 워커 요약 표시 테스트. 에디터는 가짜 프로세스."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import ue_run_tests
import ue_test_report

FAKE_EDITOR = Path(__file__).with_name("fake_editor.py")
# venv 의 python.exe 는 실제 인터프리터를 자식으로 띄우는 런처라 pid 가 달라짐
PYTHON = getattr(sys, "_base_executable", sys.executable)


@pytest.mark.parametrize(
    ("cores", "memory", "expected"),
    [
        pytest.param(16, 16.0, 3, id="ci-runner"),
        pytest.param(16, 32.0, 6, id="large-memory"),
        pytest.param(16, 15.4, 3, id="ci-runner-reported-memory"),
        pytest.param(15, 32.0, 6, id="cores-exact"),
        pytest.param(14, 32.0, 5, id="cores-short"),
        pytest.param(16, 25.5, 6, id="memory-exact"),
        pytest.param(16, 25.4, 5, id="memory-short"),
        pytest.param(128, 512.0, ue_run_tests.MAX_WORKERS, id="cap"),
        pytest.param(2, 32.0, 1, id="few-cores"),
        pytest.param(16, 4.0, 1, id="below-reserve"),
    ],
)
def test_worker_count(cores: int, memory: float, expected: int) -> None:
    assert ue_run_tests.worker_count(cores, memory) == expected


def test_machine_values_are_readable() -> None:
    assert ue_run_tests.machine_cores() >= 1
    assert ue_run_tests.machine_memory_gib() > 0.5


def _settings(tmp_path: Path, workers: int = 3, **changes: Any) -> ue_run_tests.Settings:
    values: dict[str, Any] = {
        "editor": [PYTHON, str(FAKE_EDITOR)],
        "project": tmp_path / "Game.uproject",
        "test_filter": "Game.",
        "results": tmp_path / "results",
        "work": tmp_path / "work",
        "workers": workers,
        "ready_timeout": 30.0,
        "timeout": 60.0,
        "stall_timeout": 30.0,
        "poll": 0.02,
    }
    return ue_run_tests.Settings(**{**values, **changes})


def test_editor_args_controller_and_worker(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    controller = ue_run_tests.editor_args(settings, "controller", "ABC", 23456)
    worker = ue_run_tests.editor_args(settings, "worker1", "ABC", 23456)
    for args in (controller, worker):
        assert "-SessionId=ABC" in args
        assert "-UDPMESSAGING_TRANSPORT_ENABLE=0" in args
        assert "-NullRHI" in args
    assert "-TcpMessagingListen=127.0.0.1:23456" in controller
    assert "-TcpMessagingConnect=127.0.0.1:23456" in worker
    assert "-ExecCmds=Automation RunTests Game.; Quit" in controller
    assert f"-ReportExportPath={settings.results}" in controller
    assert not [arg for arg in worker if arg.startswith(("-ExecCmds", "-ReportExportPath"))]
    # 컨트롤러가 되풀이한 다른 워커의 로그를 그 자리의 테스트가 자기 오류로 세지 않게 함
    assert "-LogCmds=LogAutomationController off" in controller
    assert not [arg for arg in worker if arg.startswith("-LogCmds")]
    assert f"-UserDir={settings.work / 'worker1'}" in worker
    assert f"-abslog={settings.results / 'logs' / 'worker1.log'}" in worker


def test_command_line_quotes_values_with_spaces() -> None:
    command = ue_run_tests.command_line(
        ["C:/Ed itor.exe", "-ExecCmds=Automation RunTests A.; Quit"]
    )
    if isinstance(command, str):
        assert command == '"C:/Ed itor.exe" -ExecCmds="Automation RunTests A.; Quit"'
    else:
        assert command == ["C:/Ed itor.exe", "-ExecCmds=Automation RunTests A.; Quit"]


def test_tree_members_skips_shared_process() -> None:
    table = {
        10: (1, 0, "UnrealEditor-Cmd.exe"),
        11: (10, 0, "ShaderCompileWorker.exe"),
        12: (10, 0, "zenserver.exe"),
        13: (12, 0, "zen-child.exe"),
        14: (11, 0, "grandchild.exe"),
        20: (1, 0, "other.exe"),
        30: (1, 10, "orphan-in-group"),
    }
    assert ue_run_tests.tree_members(table, {10}) == {10, 11, 14, 30}


def _fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **plan: Any) -> Path:
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setenv("FAKE_EDITOR", json.dumps({"shared": str(shared), **plan}))
    return shared


def _assert_all_stopped(shared: Path) -> None:
    pids = {
        int(pid)
        for path in shared.glob("*.pid*")
        for pid in path.read_text(encoding="utf-8").split()
    }
    assert pids
    table = ue_run_tests.process_table()
    # 종료 후 부모가 거두지 않은 POSIX 좀비는 /proc 에 남음
    alive = [pid for pid in pids if pid in table and not _zombie(pid)]
    assert alive == []


def _zombie(pid: int) -> bool:
    try:
        return (
            Path(f"/proc/{pid}/stat")
            .read_text(encoding="utf-8", errors="replace")
            .rpartition(")")[2]
            .split()[0]
            == "Z"
        )
    except OSError:
        return False


def test_run_success_records_distribution_and_stops_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shared = _fake(tmp_path, monkeypatch, worker1="child")
    settings = _settings(tmp_path)
    (settings.results).mkdir()
    (settings.results / "index.json").write_text("stale", encoding="utf-8")

    summary = ue_run_tests.run(settings)

    assert summary["status"] == "ok" and summary["problems"] == []
    assert (summary["launched"], summary["joined"], summary["restarts"]) == (3, 3, 0)
    assert set(summary["tests_per_worker"]) == {"controller", "worker1", "worker2"}
    assert sum(summary["tests_per_worker"].values()) == 8
    assert json.loads((settings.results / "run.json").read_text(encoding="utf-8")) == summary
    assert "controller running" in capsys.readouterr().out
    assert (shared / "child.pid").is_file()
    _assert_all_stopped(shared)


def test_run_restarts_only_worker_that_died_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _fake(tmp_path, monkeypatch, worker2="die_once")

    summary = ue_run_tests.run(_settings(tmp_path))

    assert summary["status"] == "ok" and summary["restarts"] == 1
    assert len((shared / "worker1.pids").read_text(encoding="utf-8").split()) == 1
    assert len((shared / "worker2.pids").read_text(encoding="utf-8").split()) == 2
    _assert_all_stopped(shared)


@pytest.mark.parametrize(
    ("plan", "changes", "expected"),
    [
        pytest.param(
            {"worker1": "die_always"}, {"max_restarts": 2}, "worker1", id="restarts-spent"
        ),
        pytest.param(
            {"worker1": "never_ready"}, {"ready_timeout": 1.0}, "worker1", id="never-ready"
        ),
        pytest.param(
            {"worker2": "die_running", "controller": "wait_workers"},
            {},
            "worker2",
            id="died-running",
        ),
        pytest.param({"controller": "hang"}, {"stall_timeout": 0.5}, "멈춤", id="stall"),
        pytest.param({"controller": "endless"}, {"timeout": 2.0}, "전체 시간", id="total-timeout"),
        pytest.param({"controller": "no_report"}, {}, "리포트", id="no-report"),
        pytest.param({"missing": ["worker2"]}, {}, "참여", id="missing-worker"),
    ],
)
def test_run_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plan: dict[str, Any],
    changes: dict[str, Any],
    expected: str,
) -> None:
    shared = _fake(tmp_path, monkeypatch, **plan)
    settings = _settings(tmp_path, **changes)

    summary = ue_run_tests.run(settings)

    assert summary["status"] == "run_failure" and not summary["ok"]
    assert expected in " ".join(summary["problems"])
    assert (settings.results / "run.json").is_file()
    _assert_all_stopped(shared)


def test_run_test_failure_is_not_run_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake(tmp_path, monkeypatch, controller="test_fail")

    summary = ue_run_tests.run(_settings(tmp_path))

    assert summary["status"] == "test_failure" and summary["problems"] == []
    assert summary["failed"] == 1


def test_run_interrupt_stops_processes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shared = _fake(tmp_path, monkeypatch, controller="hang")

    def interrupt(seconds: float) -> None:
        if (shared / "running").exists():
            raise KeyboardInterrupt
        real_sleep(seconds)

    real_sleep = ue_run_tests.time.sleep
    monkeypatch.setattr(ue_run_tests, "sleep", interrupt)

    with pytest.raises(KeyboardInterrupt):
        ue_run_tests.run(_settings(tmp_path))
    _assert_all_stopped(shared)


@pytest.mark.parametrize(
    ("tests", "used", "code", "status"),
    [
        pytest.param(8, 4, 0, "ok", id="all-used"),
        pytest.param(8, 3, 0, "run_failure", id="idle-worker"),
        pytest.param(4, 2, 0, "ok", id="few-tests"),
        pytest.param(8, 4, 1, "run_failure", id="exit-code-without-failure"),
    ],
)
def test_judge_distribution(tmp_path: Path, tests: int, used: int, code: int, status: str) -> None:
    index = tmp_path / "index.json"
    report = {
        "devices": [{"instance": str(i), "instanceName": f"HOST-{i}"} for i in range(4)],
        "tests": [{"state": "Success", "deviceInstance": [str(i % used)]} for i in range(tests)],
    }
    index.write_text(json.dumps(report), encoding="utf-8")
    assert ue_run_tests.judge(index, 4, code, {})["status"] == status


def test_judge_unfinished_tests_is_run_failure(tmp_path: Path) -> None:
    index = tmp_path / "index.json"
    report = {
        "devices": [{"instance": "a", "instanceName": "HOST-1"}],
        "tests": [{"state": "InProcess", "deviceInstance": ["a"]}],
    }
    index.write_text(json.dumps(report), encoding="utf-8")
    result = ue_run_tests.judge(index, 1, 255, {1: "controller"})
    assert result["status"] == "run_failure"
    assert result["tests_per_worker"] == {"controller": 1}


@pytest.mark.parametrize(
    ("status", "code"),
    [("ok", 0), ("test_failure", 1), ("run_failure", 3)],
)
def test_main_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, code: int
) -> None:
    editor, project = tmp_path / "editor", tmp_path / "Game.uproject"
    editor.touch()
    project.touch()
    seen: list[ue_run_tests.Settings] = []

    def fake_run(settings: ue_run_tests.Settings) -> dict[str, Any]:
        seen.append(settings)
        return {"status": status, "problems": []}

    monkeypatch.setattr(ue_run_tests, "run", fake_run)
    argv = ["--editor", str(editor), "--project", str(project), "--filter", "A."]
    argv += ["--results", str(tmp_path / "out"), "--workers", "2"]
    assert ue_run_tests.main(argv) == code
    assert seen[0].workers == 2
    assert not seen[0].work.exists()


@pytest.mark.parametrize("extra", [["--workers", "0"], []])
def test_main_usage_error(tmp_path: Path, extra: list[str]) -> None:
    argv = ["--editor", str(tmp_path / "no-editor"), "--project", str(tmp_path / "x.uproject")]
    argv += ["--filter", "A.", "--results", str(tmp_path / "out"), *extra]
    with pytest.raises(SystemExit) as raised:
        ue_run_tests.main(argv)
    assert raised.value.code == 2


def _report_args(tmp_path: Path) -> list[str]:
    return [
        "--index",
        str(tmp_path / "index.json"),
        "--junit",
        str(tmp_path / "junit.xml"),
        "--summary",
        str(tmp_path / "summary.md"),
    ]


RUN_JSON = {
    "launched": 6,
    "joined": 5,
    "restarts": 1,
    "startup_seconds": 35.2,
    "run_seconds": 85,
    "tests_per_worker": {"controller": 10, "worker1`\n## x": 9},
    "problems": ["잡힌 워커 부족"],
}


@pytest.mark.parametrize("has_report", [True, False])
def test_report_summary_shows_workers(tmp_path: Path, has_report: bool) -> None:
    if has_report:
        report = {"tests": [{"fullTestPath": "A.b", "state": "Success"}]}
        (tmp_path / "index.json").write_text(json.dumps(report), encoding="utf-8")
    (tmp_path / "run.json").write_text(json.dumps(RUN_JSON), encoding="utf-8")

    assert ue_test_report.main(_report_args(tmp_path)) == (0 if has_report else 1)

    lines = (tmp_path / "summary.md").read_text(encoding="utf-8").splitlines()
    worker = next(line for line in lines if line.startswith("- 워커:"))
    assert "시작 6, 참여 5, 다시 시작 1" in worker and "controller 10" in worker
    assert any("잡힌 워커 부족" in line for line in lines)
    assert not any(line.startswith("## x") for line in lines)


def test_report_rejects_oversized_and_broken_run_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_json = tmp_path / "run.json"
    run_json.write_text("[1]", encoding="utf-8")
    assert "읽기 실패" in ue_test_report.format_workers(run_json)
    monkeypatch.setattr(ue_test_report, "MAX_INDEX_BYTES", 8)
    (tmp_path / "index.json").write_text(json.dumps({"tests": [1, 2, 3]}), encoding="utf-8")
    assert ue_test_report.main(_report_args(tmp_path)) == 1


def test_report_rejects_linked_index(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "index.json"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("심볼릭 링크를 만들 권한 없음")
    with pytest.raises(ValueError, match="링크"):
        ue_test_report.read_output(link, 100)


@pytest.mark.parametrize("name", ["ue-ci.yml", "ue-release.yml"])
def test_workflow_runs_shared_runner_with_read_only_scripts(name: str) -> None:
    text = (SCRIPTS_DIR.parent / ".github/workflows" / name).read_text(encoding="utf-8")
    assert r"& 'C:\ue-scripts\ue_run_tests.ps1'" in text
    assert r".ue-workflows\scripts:C:\ue-scripts:ro" in text
    for variable in ("UE_TEST_PROJECT=", "UE_TEST_FILTER=", "UE_TEST_RESULTS="):
        assert variable in text
    assert r"Binaries\Win64\UnrealEditor-Cmd.exe' 'C:\workspace\$uprojectWin'" not in text


def test_stall_watch_counts_worker_logs(tmp_path: Path) -> None:
    settings = _settings(tmp_path, workers=2)
    cluster = ue_run_tests.Cluster(settings)
    cluster.processes = {"worker1": None, "controller": None}
    log = ue_run_tests.log_path(settings, "worker1")
    log.parent.mkdir(parents=True)
    assert cluster._log_bytes() == 0
    log.write_bytes(b"12345")
    assert cluster._log_bytes() == 5
